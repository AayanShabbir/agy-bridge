"""Conversation identity: one cascade per conversation, climbing step, app grammar."""
import os
import re
import sqlite3
import sys
import tempfile
import time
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
        # Labels follow the message list (one user turn → index 0), not the store.
        self.assertEqual(l1["last_step_index"], "0")
        self.assertEqual(l2["last_step_index"], "0")
        con = sqlite3.connect(bridge._CONV_DB)
        try:
            self.assertEqual(con.execute("SELECT step FROM conv").fetchone()[0], 2)
        finally:
            con.close()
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
        self.assertEqual(a["request"]["labels"]["last_step_index"], "0")
        self.assertEqual(b["request"]["labels"]["last_step_index"], "0")

    def test_every_label_is_a_string_and_ids_are_well_formed(self):
        r = self._turn()
        lab = r["request"]["labels"]
        self.assertTrue(all(isinstance(v, str) for v in lab.values()), lab)
        self.assertTrue(UUID36.match(lab["cascade_id"]))
        self.assertTrue(UUID36.match(lab["trajectory_id"]))
        self.assertNotIn("last_execution_id", lab)

    def test_state_survives_a_new_process(self):
        r1 = self._turn()
        with mock.patch.object(bridge, "_CONV_LOCK", bridge.threading.Lock()):
            r2 = self._turn()  # same DB file, fresh lock == fresh process view
        self.assertEqual(r1["request"]["labels"]["cascade_id"],
                         r2["request"]["labels"]["cascade_id"])
        con = sqlite3.connect(bridge._CONV_DB)
        try:
            self.assertEqual(con.execute("SELECT step FROM conv").fetchone()[0], 2)
        finally:
            con.close()


class ConversationDbSpeedTests(unittest.TestCase):
    """conversations.db keeps one WAL connection instead of reopening per turn."""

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

    def test_the_database_stays_in_wal_mode_across_turns(self):
        self._turn()
        self._turn()
        con = sqlite3.connect(bridge._CONV_DB)
        try:
            self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
        finally:
            con.close()

    def test_one_connection_is_reused_between_turns(self):
        self._turn()
        first = bridge._conv_db()
        self._turn()
        self.assertIs(bridge._conv_db(), first)

    def test_stale_rows_are_pruned_at_most_every_six_hours(self):
        self._turn()
        con = bridge._conv_db()

        def add_stale(key):
            con.execute(
                "INSERT OR REPLACE INTO conv(key,cascade,trajectory,step,last_execution_id,used_claude,updated)"
                " VALUES(?,?,?,?,?,?,?)", (key, "c", "t", 1, "e", 0, time.time() - 40 * 86400))
            con.commit()

        with mock.patch.object(bridge, "_CONV_PRUNE_AT", 0.0):
            add_stale("old")
            self._turn(conv="conv-2")
            self.assertIsNone(con.execute("SELECT key FROM conv WHERE key='old'").fetchone())

        bridge._CONV_PRUNE_AT = time.time()
        add_stale("old2")
        self._turn(conv="conv-3")
        self.assertIsNotNone(con.execute("SELECT key FROM conv WHERE key='old2'").fetchone())


if __name__ == "__main__":
    unittest.main()

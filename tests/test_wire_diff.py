"""The wire-parity diff harness runs headless and produces a usable matrix.

No network, no credentials: tools/wire_diff.py stubs the transport funnels.
"""
import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tools import wire_diff  # noqa: E402


class WireParityTests(unittest.TestCase):
    def test_diff_returns_full_matrix_with_evidence(self):
        rows = wire_diff.diff()
        self.assertGreaterEqual(len(rows), 30)
        for row in rows:
            self.assertTrue(row["evidence"].strip(), row["item"])
            self.assertIn(row["verdict"], wire_diff.VERDICTS, row["item"])
            self.assertTrue(row["app_rule"].strip(), row["item"])
            self.assertIn(row["section"], wire_diff.SECTIONS, row["item"])
        self.assertFalse(any(r["verdict"] == "MISSING_IN_BRIDGE" for r in rows),
                         [r["item"] for r in rows if r["verdict"] == "MISSING_IN_BRIDGE"])
        self.assertTrue(any(r["verdict"] == "UNVERIFIED" for r in rows))

    def test_request_id_travels_in_the_body_not_the_headers(self):
        rec = wire_diff.capture("default", {})
        self.assertNotIn("Request_id", rec["headers"])
        self.assertNotIn("request_id", rec["headers"])
        body = json.loads(rec["body"])
        self.assertTrue(body["requestId"].startswith("agent/" + body["request"]["labels"]["cascade_id"]))
        self.assertEqual(body["request"]["labels"]["request_id"].rsplit("-", 1)[0],
                         body["request"]["labels"]["trajectory_id"])


if __name__ == "__main__":
    unittest.main()

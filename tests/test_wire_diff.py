"""The wire-parity diff harness runs headless and produces a usable matrix.

No network, no credentials: tools/wire_diff.py stubs the transport funnels.
"""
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
        self.assertTrue(any(r["verdict"] == "MISSING_IN_BRIDGE" for r in rows))
        self.assertTrue(any(r["verdict"] == "UNVERIFIED" for r in rows))


if __name__ == "__main__":
    unittest.main()

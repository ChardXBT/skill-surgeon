"""Exercise baseline validation without scanning skill directories."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from surgeon.baseline import diff_baseline
from surgeon.model import Finding


class BaselineInputShapeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "baseline.json"
        self.current = Finding("S007", "warn", "demo", Path("SKILL.md"), "new finding")
        self.report = SimpleNamespace(findings=[self.current], score=lambda: 83)

    def diff(self, data):
        self.path.write_bytes(data)
        try:
            return diff_baseline(self.path, self.report)
        finally:
            self.assertEqual(self.path.read_bytes(), data)

    def test_malformed_json(self):
        with self.assertRaisesRegex(SystemExit, "cannot read baseline"):
            self.diff(b'{"findings":')

    def test_invalid_envelopes(self):
        for data in (b"[]", b"{}", b'{"findings": {}}'):
            with self.subTest(data=data):
                with self.assertRaisesRegex(SystemExit, "is not a surgeon baseline"):
                    self.diff(data)

    def test_empty_findings(self):
        result = self.diff(b'{"findings": []}')
        self.assertEqual(result["new"], [self.current])
        self.assertEqual(result["resolved"], [])
        self.assertEqual(result["unchanged"], 0)
        self.assertIsNone(result["score_then"])
        self.assertEqual(result["score_now"], 83)
        self.assertEqual(result["saved"], "?")

    def test_mixed_rows_keep_only_the_resolved_finding(self):
        resolved = {"rule": "S007", "skill": "demo", "message": "old finding"}
        old = {"score": 71, "saved": "earlier", "findings": [None, 0, resolved, [], "junk"]}
        result = self.diff(json.dumps(old).encode("utf-8"))
        self.assertEqual(result["new"], [self.current])
        self.assertEqual(result["resolved"], [resolved])
        self.assertEqual(result["unchanged"], 0)
        self.assertEqual(result["score_then"], 71)
        self.assertEqual(result["score_now"], 83)
        self.assertEqual(result["saved"], "earlier")


if __name__ == "__main__":
    unittest.main()

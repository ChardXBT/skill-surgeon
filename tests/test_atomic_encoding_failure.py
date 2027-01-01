"""Exercise real codec failures during atomic text writes."""

import tempfile
import unittest
from pathlib import Path

from surgeon.atomic import atomic_write_text


class AtomicEncodingFailureTests(unittest.TestCase):
    def test_ascii_failure_preserves_destination_and_allows_utf8_retry(self):
        text = "snowman \u2603"
        for original in (None, b"original\x00\xff"):
            with self.subTest(original=original), tempfile.TemporaryDirectory() as directory:
                target = Path(directory) / "output.txt"
                if original is not None:
                    target.write_bytes(original)

                with self.assertRaises(UnicodeEncodeError):
                    atomic_write_text(target, text, encoding="ascii")

                if original is None:
                    self.assertFalse(target.exists())
                else:
                    self.assertEqual(target.read_bytes(), original)
                self.assertEqual(list(target.parent.glob(".surgeon-*")), [])

                atomic_write_text(target, text, encoding="utf-8")
                self.assertEqual(target.read_bytes(), text.encode("utf-8"))
                self.assertEqual(list(target.parent.glob(".surgeon-*")), [])

    def test_ascii_accepts_plain_text(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "output.txt"
            atomic_write_text(target, "plain text", encoding="ascii")
            self.assertEqual(target.read_bytes(), b"plain text")
            self.assertEqual(list(target.parent.glob(".surgeon-*")), [])


if __name__ == "__main__":
    unittest.main()

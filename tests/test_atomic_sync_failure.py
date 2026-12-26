"""A failed file sync must stop publication of the flushed text."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from surgeon.atomic import atomic_write_text


class AtomicSyncFailureTests(unittest.TestCase):
    def test_sync_failure_prevents_replace_and_allows_retry(self):
        for original in (None, b"existing\x00\xff"):
            with self.subTest(original=original), tempfile.TemporaryDirectory() as directory:
                target = Path(directory) / "state.txt"
                if original is not None:
                    target.write_bytes(original)
                failure = OSError("simulated sync failure")

                def fail_sync(fd):
                    self.assertEqual(os.fstat(fd).st_size, len(b"pending"))
                    raise failure

                with (
                    mock.patch("surgeon.atomic.os.fsync", side_effect=fail_sync) as sync,
                    mock.patch("surgeon.atomic.os.replace", wraps=os.replace) as replace,
                ):
                    with self.assertRaises(OSError) as raised:
                        atomic_write_text(target, "pending")
                    self.assertIs(raised.exception, failure)
                    sync.assert_called_once()
                    replace.assert_not_called()

                if original is None:
                    self.assertFalse(target.exists())
                else:
                    self.assertEqual(target.read_bytes(), original)
                self.assertEqual(list(target.parent.glob(".surgeon-*")), [])

                atomic_write_text(target, "recovered")
                self.assertEqual(target.read_bytes(), b"recovered")
                self.assertEqual(list(target.parent.glob(".surgeon-*")), [])


if __name__ == "__main__":
    unittest.main()

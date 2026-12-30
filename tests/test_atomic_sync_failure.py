"""A failed file sync must stop atomic publication after text is flushed."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from surgeon.atomic import atomic_write_text


def _temporary_siblings(directory: Path) -> list[Path]:
    return sorted(
        path for path in directory.iterdir()
        if path.name.startswith(".surgeon-")
    )


class TestAtomicSyncFailure(unittest.TestCase):
    def _assert_sync_failure_stops_publication(self, *, preexisting: bool) -> None:
        sentinel = OSError("sentinel fsync failure before atomic replacement")
        recovered = '{"recovered": true, "source": "invented-fixture"}\n'
        pending = '{"pending": true, "source": "invented-fixture"}\n'
        original = '{"original": true, "source": "invented-fixture"}\n'

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "state.json"
            if preexisting:
                target.write_text(original, encoding="utf-8")

            with mock.patch("surgeon.atomic.os.fsync", side_effect=sentinel) as fsync, \
                    mock.patch("surgeon.atomic.os.replace", wraps=os.replace) as replace:
                with self.assertRaises(OSError) as raised:
                    atomic_write_text(target, pending)

                self.assertIs(raised.exception, sentinel)
                self.assertGreaterEqual(fsync.call_count, 1)
                self.assertEqual(0, replace.call_count)

            self.assertEqual([], _temporary_siblings(root))
            if preexisting:
                self.assertTrue(target.exists())
                self.assertEqual(original, target.read_text(encoding="utf-8"))
                self.assertEqual(["state.json"], sorted(path.name for path in root.iterdir()))
            else:
                self.assertFalse(target.exists())
                self.assertEqual([], list(root.iterdir()))

            atomic_write_text(target, recovered)
            self.assertEqual(recovered, target.read_text(encoding="utf-8"))
            self.assertEqual([], _temporary_siblings(root))
            self.assertEqual(["state.json"], sorted(path.name for path in root.iterdir()))

    def test_fsync_failure_leaves_new_destination_absent(self):
        self._assert_sync_failure_stops_publication(preexisting=False)

    def test_fsync_failure_preserves_prepopulated_destination(self):
        self._assert_sync_failure_stops_publication(preexisting=True)


if __name__ == "__main__":
    unittest.main()

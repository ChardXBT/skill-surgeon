"""Atomic text writes for state files.

The target is never opened for writing directly: write a temporary sibling,
flush and fsync it, then atomically replace the target. Readers therefore see
either the old complete file or the new complete file, never a truncated write.
"""

from __future__ import annotations

import os
import stat
import tempfile
import time
from pathlib import Path

_REPLACE_ATTEMPTS = 5
_RETRY_DELAY_SECONDS = 0.05


def _replace_with_retry(src: Path, dst: Path) -> None:
    """os.replace with a short backoff for Windows' transient file locking."""
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(_RETRY_DELAY_SECONDS * (attempt + 1))


def atomic_write_text(path: str | Path, text: str, encoding: str = "utf-8") -> None:
    """Write `text` to `path` atomically, removing the temp file on failure."""
    target = Path(path)
    try:
        target_mode = stat.S_IMODE(target.stat().st_mode)
    except FileNotFoundError:
        target_mode = None
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
                mode="w", encoding=encoding, dir=target.parent,
                prefix=".surgeon-", suffix=".tmp", delete=False) as tmp:
            temp_path = Path(tmp.name)
            if target_mode is not None:
                os.chmod(temp_path, target_mode)
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        _replace_with_retry(temp_path, target)
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass

# Partial-Write Fixture Guide

Maps what survives an interrupted atomic skill write across four failure stages. Documentation only — no real files, installations, or external actions.

## Scope and sources

- Default branch checked at `e37c64502c8c3d7eb5b6613f489a1a70619ffc2e`.
- Implementation: `surgeon/atomic.py` — `atomic_write_text`, `_replace_with_retry`, `_discard_temp`, constants `_REPLACE_ATTEMPTS`, `_RETRY_DELAY_SECONDS`, `_WINDOWS`.
- Tests: `tests/test_atomic_write.py` — `TestAtomicWriteText`, `TestAtomicOutputCompatibility`, `TestListedWriteSites`, `TestRemainingCliAtomicWrites`.
- Partial-writer fixture: `tests/test_atomic_write.py::_PartialThenFail`.
- Draft PR only. Adds only this file.

## atomic_write_text flow

Source: `surgeon/atomic.py` lines defining `atomic_write_text`.

```
1. Resolve target  — if target.is_symlink(): target = target.resolve()
2. Capture mode    — target_mode = stat.S_IMODE(target.stat().st_mode)
                      FileNotFoundError → target_mode = None
3. Create temp     — NamedTemporaryFile(dir=target.parent, prefix=".surgeon-",
                      suffix=".tmp", delete=False)
4. Copy perms      — if target_mode is not None: os.chmod(temp_path, target_mode)
5. Write body      — tmp.write(text)
6. Flush            — tmp.flush()
7. Fsync            — os.fsync(tmp.fileno())
   ── context manager closes temp (delete=False keeps the file) ──
8. Replace          — _replace_with_retry(temp_path, target)
                      up to _REPLACE_ATTEMPTS (5) PermissionError retries
                      backoff: _RETRY_DELAY_SECONDS * (attempt + 1) = 0.05, 0.10, 0.15, 0.20
9. On any exception — if temp_path is not None:
                        _discard_temp(temp_path)
                        if _discard_temp raises OSError:
                          raise write_error from cleanup_error
                      raise write_error
```

The target is never opened for writing. Readers see either the old complete file or the new complete file.

## The partial writer fixture

Symbol: `_PartialThenFail` in `tests/test_atomic_write.py`.

Wraps a real `tempfile.NamedTemporaryFile`. On the first `write(data)` call it writes `data[:max(1, len(data) // 2)]` to the underlying temp, flushes, then raises `OSError("simulated crash after partial write")`. The partial bytes land in the temp file, never in the target. Subsequent `write` calls delegate to the wrapped file (but are never reached because the exception propagates). All other attribute access delegates via `__getattr__`.

Used by:
- `TestAtomicWriteText.test_partial_write_failure_preserves_old_file_and_cleans_temp`
- `TestListedWriteSites.test_mid_write_failure_in_baseline_write_preserves_old_file`
- `TestRemainingCliAtomicWrites.test_mid_write_failure_at_remaining_cli_sites_preserves_old_and_absent_files`

## Failure-stage map

### Stage 1 — Write failure (temp body write raises)

**Trigger:** `tmp.write(text)` raises after writing partial data to the temp.

**What happens:** The exception propagates out of the `with` block. The context manager closes the temp file (`delete=False` keeps it on disk). `temp_path` was already assigned before `write` was called, so the `except BaseException` handler calls `_discard_temp(temp_path)`, which unlinks the temp. `_replace_with_retry` is never reached. The target is never opened for writing.

| Aspect | Existing target | Absent target |
|---|---|---|
| `target_mode` | captured from `target.stat()` (e.g. `0o640`) | `None` (FileNotFoundError) |
| Temp `os.chmod` | applied — copies old mode onto temp | not applied — temp keeps default `NamedTemporaryFile` perms |
| Temp content after failure | half payload written + flushed, not fsynced | same |
| Old bytes | preserved — target never opened for writing | N/A — target does not exist |
| Permissions | preserved — target inode untouched | N/A |
| Temp after cleanup | unlinked — directory contains target only | unlinked — directory is empty |
| Surfaced exception | `OSError("simulated crash after partial write")` | same |

**Observed results (test assertions):**

Existing target — `TestAtomicWriteText.test_partial_write_failure_preserves_old_file_and_cleans_temp`:
- Asserts `OSError` matching `"simulated crash"`.
- Asserts `target.read_text() == '{"old": "state"}\n'` (old bytes preserved).
- Asserts `[p.name for p in root.iterdir()] == ["state.json"]` (temp cleaned up).

Existing target via `save_baseline` — `TestListedWriteSites.test_mid_write_failure_in_baseline_write_preserves_old_file`:
- Asserts `OSError` matching `"simulated crash"`.
- Asserts old content `'{"surgeon_baseline": 1, "findings": []}\n'` preserved.
- Asserts `["baseline.json"]` is the only file.

Absent and existing targets across CLI sites — `TestRemainingCliAtomicWrites.test_mid_write_failure_at_remaining_cli_sites_preserves_old_and_absent_files`:
- Sub-tests for six output files (`scan-plan.json`, `scan.md`, `scan.json`, `fix-log.md`, `tailor-plan.json`, `coverage.json`), each run with `had_existing=True` and `had_existing=False`.
- Existing: asserts old content `'{"old": true}\n'` preserved and only the target filename remains in `case_dir`.
- Absent: asserts `target.exists()` is `False` and `list(case_dir.iterdir()) == []`.
- The mock conditionally fails only temps created in `case_dir` (`kw.get("dir") == case_dir`), letting auxiliary writes succeed.

**Derived expectations not explicitly asserted:**
- The partial bytes in the temp file are flushed to the OS but never `fsync`-ed (step 7 is never reached). They are discarded when the temp is unlinked.
- On an absent target, the temp file's permissions are the `NamedTemporaryFile` default (typically `0o600` on POSIX). These do not become the target's permissions because the replace never happens.

### Stage 2 — Transient replacement (os.replace retries then succeeds)

**Trigger:** `os.replace` raises `PermissionError` on the first attempts but succeeds within `_REPLACE_ATTEMPTS` (5).

**What happens:** `_replace_with_retry` catches `PermissionError`, sleeps `_RETRY_DELAY_SECONDS * (attempt + 1)`, and retries. On success the temp inode becomes the target inode. The old target inode (if any) is orphaned and reclaimed by the filesystem.

Retry schedule (derived from `_REPLACE_ATTEMPTS = 5`, `_RETRY_DELAY_SECONDS = 0.05`):

| Attempt | Sleep before next (seconds) |
|---|---|
| 0 | 0.05 |
| 1 | 0.10 |
| 2 | 0.15 |
| 3 | 0.20 |
| 4 | (last attempt — raises on failure) |

| Aspect | Existing target | Absent target |
|---|---|---|
| Replace outcome | succeeds — old bytes replaced by new | succeeds — target created with new bytes |
| Permissions | new content with old mode (temp was chmod'd) | new content with default temp perms |
| Temp after success | consumed by `os.replace` — gone | same |
| Surfaced exception | none | none |

**Observed results:**

Absent target — `TestAtomicWriteText.test_replace_retries_permission_error_then_succeeds`:
- `flaky_replace` raises `PermissionError` on calls 1 and 2, succeeds on call 3.
- Asserts `calls == 3`.
- Asserts `sleep.call_count == 2`.
- Asserts `target.read_text() == "new\n"`.
- Target was absent before the call (no `write_text` precedes it).

Existing target with a real concurrent reader — `TestAtomicWriteText.test_replace_retries_past_real_concurrent_reader_lock`:
- A reader thread holds the target open for 0.08 s.
- `atomic_write_text(target, "new\n")` succeeds (retries past the lock).
- Asserts `target.read_text() == "new\n"`.
- Asserts `[target.name]` is the only file in the directory.

Concurrent readers — `TestAtomicWriteText.test_concurrent_readers_never_parse_a_partial_file`:
- Writer + 3 reader threads, 80 versions.
- Asserts `errors == []` — readers never see a partial or invalid file.
- Asserts final file is valid JSON and only `target.name` exists.
- See Platform-specific behavior for Windows notes.

### Stage 3 — Unrecoverable replacement (os.replace exhausts retries)

**Trigger:** `os.replace` raises `PermissionError` on all 5 attempts.

**What happens:** After the 5th attempt, `_replace_with_retry` re-raises the `PermissionError`. The `except BaseException` handler calls `_discard_temp(temp_path)`, which unlinks the temp. The target is untouched.

| Aspect | Existing target | Absent target |
|---|---|---|
| Replace attempts | 5 (all fail) | not tested |
| Old bytes | preserved | not tested |
| Permissions | preserved | not tested |
| Temp after cleanup | unlinked — directory contains target only | not tested |
| Surfaced exception | `PermissionError("still locked")` | not tested |

**Observed results:**

Existing target — `TestAtomicWriteText.test_replace_permission_error_cleans_temp_and_raises`:
- `os.replace` always raises `PermissionError("still locked")`; `time.sleep` is mocked.
- Asserts `replace.call_count == 5`.
- Asserts `PermissionError` matching `"still locked"`.
- Asserts `target.read_text() == "old\n"`.
- Asserts `["state.json"]` is the only file in the directory.

**Derived expectations not explicitly asserted:**
- On an absent target, the same behavior is expected: target remains absent, temp is unlinked, `PermissionError` is raised. No test covers this.
- Only `PermissionError` triggers retries. Any other exception from `os.replace` (e.g. `OSError` for cross-device link, `FileNotFoundError` if the temp vanished) propagates immediately without retry. The cleanup handler still catches `BaseException` and discards the temp, but no test covers a non-`PermissionError` replace failure.

### Stage 4 — Failing temporary cleanup (_discard_temp raises)

**Trigger:** The write or replace fails, and `_discard_temp` also fails when unlinking the temp.

**What happens:** `_discard_temp` tries `path.unlink()`. On `FileNotFoundError` it returns. On `PermissionError`, behavior splits by platform (see below). If `_discard_temp` raises `OSError`, the handler chains it as `__cause__` on the original write error and re-raises the original write error.

Source: `_discard_temp` in `surgeon/atomic.py`.

#### Non-Windows path

On non-Windows (`_WINDOWS is False`), a `PermissionError` from `path.unlink()` re-raises immediately out of `_discard_temp`.

| Aspect | Existing target |
|---|---|
| Write error | `OSError("original write failure")` (from `os.fsync`) |
| Cleanup error | `PermissionError("cleanup failed")` (from `Path.unlink`) |
| Old bytes | preserved — `target.read_bytes() == b"old"` |
| Permissions | preserved — target untouched |
| Temp after cleanup | **left behind** — 1 `.surgeon-*.tmp` file remains |
| Surfaced exception | `OSError("original write failure")` with `__cause__` = `PermissionError("cleanup failed")` |

**Observed results:**

`TestAtomicOutputCompatibility.test_failed_cleanup_keeps_original_write_error_visible`:
- `os.fsync` mocked to raise `OSError("original write failure")`.
- `Path.unlink` mocked to raise `PermissionError("cleanup failed")`.
- Asserts `OSError` matching `"original write failure"`.
- Asserts `error.exception.__cause__` is `PermissionError`.
- Asserts `target.read_bytes() == b"old"`.
- Asserts `len(list(parent.glob(".surgeon-*.tmp"))) == 1` (temp left behind).
- Manually unlinks the leftover after assertions.
- Target was existing.

#### Windows path (simulated)

On Windows (`_WINDOWS is True`), a `PermissionError` from `path.unlink()` falls through to a chmod+retry: `path.chmod(stat.S_IREAD | stat.S_IWRITE)` then `path.unlink()` again. If the second unlink also fails with a non-`FileNotFoundError`, it propagates.

`TestAtomicOutputCompatibility.test_windows_cleanup_only_clears_attributes_on_its_temporary_file`:
- `_WINDOWS` mocked to `True`.
- `os.replace` mocked to always raise `PermissionError("destination busy")`; `time.sleep` mocked.
- `Path.unlink` patched: first call raises `PermissionError("simulated read-only temp")`, second call succeeds.
- `Path.chmod` patched to record calls.
- Asserts `PermissionError` matching `"destination busy"`.
- Asserts 2 unlink attempts, both on the same path.
- Asserts `remove()` checks `self.assertNotEqual(path, target)` — never touches the target.
- Asserts `attribute_changes == [(temp_path, stat.S_IREAD | stat.S_IWRITE)]` — chmod only on the temp.
- Asserts `target.read_bytes() == b"old"`.
- Asserts `set(parent.iterdir()) == {target}` — no leftover temp.
- Target was existing.

#### Windows path (native)

`TestAtomicWriteText.test_windows_native_readonly_temp_cleanup_preserves_target`:
- Skipped unless `os.name == "nt"`.
- `os.replace` mocked to `mark_readonly_then_fail`: sets `Path(src).chmod(stat.S_IREAD)` on the temp, then raises `PermissionError("simulated locked target")`.
- `time.sleep` mocked.
- Asserts `PermissionError` matching `"simulated locked target"`.
- Asserts 1 temp created and `created_temps[0].exists()` is `False` (cleaned up via chmod+unlink fallback).
- Asserts `target.read_text() == "old\n"`.
- Asserts `["state.json"]` is the only file in the directory.
- Target was existing.

**Derived expectations not explicitly asserted:**
- On an absent target with a failing cleanup, the original write error should still surface with the cleanup error chained as `__cause__`. The temp should be left behind. No test covers this.
- On Windows, if the second `unlink()` in `_discard_temp` also fails with `PermissionError` (not `FileNotFoundError`), it propagates out of `_discard_temp` as `OSError` and is chained as `__cause__`. No test covers this double-failure.

## Absent vs existing target

Comparison across all four stages.

| Stage | Aspect | Existing target | Absent target |
|---|---|---|---|
| 1 Write failure | Old bytes | preserved | N/A (never existed) |
| 1 Write failure | Permissions | preserved (inode untouched) | N/A |
| 1 Write failure | Temp chmod | applied (copies old mode) | not applied (default mode) |
| 1 Write failure | Temp after cleanup | unlinked | unlinked |
| 1 Write failure | Directory contents | target only | empty |
| 1 Write failure | Exception | `OSError("simulated crash after partial write")` | same |
| 2 Transient replace | Old bytes | replaced with new | N/A (created with new) |
| 2 Transient replace | Permissions | new content, old mode | new content, default temp mode |
| 2 Transient replace | Temp | consumed by `os.replace` | same |
| 2 Transient replace | Exception | none | none |
| 3 Unrecoverable replace | Old bytes | preserved | not tested |
| 3 Unrecoverable replace | Permissions | preserved | not tested |
| 3 Unrecoverable replace | Temp after cleanup | unlinked | not tested |
| 3 Unrecoverable replace | Exception | `PermissionError` | not tested |
| 4 Failing cleanup | Old bytes | preserved | not tested |
| 4 Failing cleanup | Temp after cleanup | left behind (non-Windows) / cleaned (Windows) | not tested |
| 4 Failing cleanup | Exception | original write error, cleanup chained as `__cause__` | not tested |

### Permission preservation on success

`TestAtomicWriteText.test_existing_file_permissions_are_preserved`:
- Skipped on Windows (`@unittest.skipIf(os.name == "nt", "Windows permission bits are not POSIX modes")`).
- Creates target with `0o640`.
- Asserts after `atomic_write_text`: `stat.S_IMODE(target.stat().st_mode) == 0o640`.
- Confirms step 4 (`os.chmod(temp_path, target_mode)`) preserves the existing mode through the replace.

**Derived expectation not tested:** On an absent target, the created file inherits the temp file's default permissions (from `NamedTemporaryFile`), not the old mode (there is no old mode). No test asserts what these default permissions are.

### Symlink handling

`TestAtomicOutputCompatibility.test_existing_output_symlink_keeps_pointing_at_replaced_referent`:
- `link.symlink_to(target.name)` (relative symlink).
- `atomic_write_text(link, "new")`.
- Asserts `link.is_symlink()` is `True` (symlink preserved).
- Asserts `target.read_bytes() == b"new"` (referent updated).
- Asserts `link.read_bytes() == b"new"` (symlink still resolves).
- Asserts `set(parent.iterdir()) == {target, link}` (no leftover temp).

**Derived expectation not tested:** No failure-stage test covers a symlink target. On a write failure through a symlink, the referent should survive with old bytes and the symlink should remain intact, but this is not explicitly asserted.

### Fsync ordering

`TestAtomicWriteText.test_fsync_runs_before_replace`:
- Asserts events == `["fsync", "replace"]` — fsync (step 7) runs before replace (step 8).

## Platform-specific behavior

| Behavior | Platform | Source | Evidence |
|---|---|---|---|
| Permission bits preserved on existing target | POSIX only | `test_existing_file_permissions_are_preserved` skip guard | skipped on `os.name == "nt"` |
| Read-only temp chmod+unlink fallback | Windows (`_WINDOWS is True`) | `_discard_temp` Windows branch | `test_windows_cleanup_only_clears_attributes_on_its_temporary_file` (simulated), `test_windows_native_readonly_temp_cleanup_preserves_target` (native) |
| `_replace_with_retry` backoff for transient file locking | all platforms, designed for Windows | `_replace_with_retry` docstring | `test_replace_retries_permission_error_then_succeeds`, `test_replace_retries_past_real_concurrent_reader_lock` |
| Reader `PermissionError` during active `os.replace` | Windows NTFS | `test_concurrent_readers_never_parse_a_partial_file` reader comment | readers catch `PermissionError` on `os.name == "nt"`; on other platforms it is recorded as an error |
| Writer `PermissionError` from concurrent readers holding target open | Windows (Python `open()` omits `FILE_SHARE_DELETE`) | `test_concurrent_readers_never_parse_a_partial_file` writer comment | on `os.name == "nt"` the writer catches `PermissionError` and appends to `writer_permission_errors`; on other platforms it re-raises |
| Native read-only temp cleanup | Windows only | `test_windows_native_readonly_temp_cleanup_preserves_target` skip guard | `@unittest.skipUnless(os.name == "nt", ...)` |

## Gaps and untested paths

1. **Absent target + unrecoverable replacement (Stage 3):** No test where the target is absent and `os.replace` fails all 5 attempts. Derived expectation: target remains absent, temp unlinked, `PermissionError` raised. Not asserted.
2. **Absent target + failing cleanup (Stage 4):** No test where the target is absent and `_discard_temp` fails. Derived expectation: original write error raised with cleanup error as `__cause__`, temp left behind. Not asserted.
3. **Absent target + permission bits on success:** `test_round_trip_empty_unicode_and_large_writes` creates an absent target and checks content bytes but not permission bits. The default `NamedTemporaryFile` permissions that become the target's mode are not asserted.
4. **Non-`PermissionError` from `os.replace`:** `_replace_with_retry` only catches `PermissionError`. A different `OSError` (cross-device link, vanished temp) propagates immediately. The `except BaseException` cleanup still runs, but no test covers this path.
5. **Symlink target with failure:** `test_existing_output_symlink_keeps_pointing_at_replaced_referent` tests success only. No failure-stage test covers a symlink target.
6. **Double-failure on Windows cleanup:** If the second `unlink()` in `_discard_temp`'s Windows branch also raises `PermissionError`, it propagates. No test covers this.
7. **`FileNotFoundError` in Windows cleanup retry:** `_discard_temp` catches `FileNotFoundError` after the chmod+unlink retry (temp vanished between first and second attempt). Not tested.
8. **`target.parent` does not exist:** If the target's parent directory is absent, `NamedTemporaryFile(dir=target.parent, ...)` raises. No test covers this.
9. **Encoding failures:** `atomic_write_text` accepts an `encoding` parameter (default `"utf-8"`). No test covers a `UnicodeEncodeError` during `tmp.write(text)` for non-UTF-8 encodable input.
10. **`test_concurrent_readers_never_parse_a_partial_file` references `writer_permission_errors` before its definition:** The variable is defined after the `writer()` function but before the thread starts. This works due to Python's late binding for closures but is not a gap in coverage — it is a code-level observation.

## Summary of survival guarantees

| What | Survives an interrupted update? | Mechanism |
|---|---|---|
| Old target bytes (existing target) | Yes — target is never opened for writing | write goes to a temp sibling; replace is the only mutation point |
| Old target permissions (existing target) | Yes — on POSIX, mode is captured and re-applied to the temp before replace | `os.chmod(temp_path, target_mode)` at step 4 |
| Temp file on write/replace failure | Unlinked by `_discard_temp` (except when cleanup itself fails) | `except BaseException` handler |
| Original exception visibility | Yes — if cleanup fails, original write error is raised with cleanup error as `__cause__` | `raise write_error from cleanup_error` |
| Symlink alias | Yes — symlink is resolved to its referent; the symlink itself is never replaced | `if target.is_symlink(): target = target.resolve()` |
| Partial write in temp | Never visible to readers — temp has a different name (`.surgeon-*.tmp`) | `NamedTemporaryFile(prefix=".surgeon-", suffix=".tmp")` |

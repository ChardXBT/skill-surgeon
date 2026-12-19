"""Regression tests for crash-safe state and JSON writes."""

from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from surgeon import cli
from surgeon.atomic import atomic_write_text
from surgeon.baseline import save_baseline
from surgeon.model import Report


class _PartialThenFail:
    """A NamedTemporaryFile stand-in whose first write persists half the payload."""

    def __init__(self, wrapped):
        self._wrapped = wrapped
        self._failed = False

    def write(self, data):
        if not self._failed:
            self._failed = True
            self._wrapped.write(data[: max(1, len(data) // 2)])
            self._wrapped.flush()
            raise OSError("simulated crash after partial write")
        return self._wrapped.write(data)

    def __enter__(self):
        self._wrapped.__enter__()
        return self

    def __exit__(self, *args):
        return self._wrapped.__exit__(*args)

    def __getattr__(self, name):
        return getattr(self._wrapped, name)


def _write_skill(root: Path) -> Path:
    skill = root / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\n"
        "name: demo\n"
        "description: Use when testing atomic writes.\n"
        "---\n"
        "body\n",
        encoding="utf-8")
    return skill


class TestAtomicWriteText(unittest.TestCase):
    def test_round_trip_empty_unicode_and_large_writes(self):
        cases = {
            "empty": "",
            "unicode": '{"snowman":"☃","accent":"café"}\n',
            "large": "x" * 200_000,
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            control_dir = root / "control"
            control_dir.mkdir()
            for name, text in cases.items():
                with self.subTest(name=name):
                    target = root / f"{name}.txt"
                    control = control_dir / f"{name}.txt"
                    control.write_text(text, encoding="utf-8")
                    atomic_write_text(target, text)
                    self.assertEqual(text, target.read_text(encoding="utf-8"))
                    self.assertEqual(control.read_bytes(), target.read_bytes())
                    self.assertEqual([], [p for p in root.iterdir()
                                          if p.name.startswith(".surgeon-")])
                    target.unlink()

    @unittest.skipIf(os.name == "nt", "Windows permission bits are not POSIX modes")
    def test_existing_file_permissions_are_preserved(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "state.json"
            target.write_text("old\n", encoding="utf-8")
            target.chmod(0o640)

            atomic_write_text(target, "new\n")

            self.assertEqual("new\n", target.read_text(encoding="utf-8"))
            self.assertEqual(0o640, stat.S_IMODE(target.stat().st_mode))

    def test_fsync_runs_before_replace(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "state.json"
            real_fsync = os.fsync
            real_replace = os.replace
            events = []

            def fsync(fd):
                events.append("fsync")
                return real_fsync(fd)

            def replace(src, dst):
                events.append("replace")
                return real_replace(src, dst)

            with mock.patch("surgeon.atomic.os.fsync", side_effect=fsync), \
                    mock.patch("surgeon.atomic.os.replace", side_effect=replace):
                atomic_write_text(target, "new\n")

            self.assertEqual(["fsync", "replace"], events)
            self.assertEqual("new\n", target.read_text(encoding="utf-8"))

    def test_partial_write_failure_preserves_old_file_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "state.json"
            old = '{"old": "state"}\n'
            target.write_text(old, encoding="utf-8")
            real_named_temp = tempfile.NamedTemporaryFile

            def failing_tempfile(*args, **kwargs):
                return _PartialThenFail(real_named_temp(*args, **kwargs))

            with mock.patch("surgeon.atomic.tempfile.NamedTemporaryFile",
                            side_effect=failing_tempfile):
                with self.assertRaisesRegex(OSError, "simulated crash"):
                    atomic_write_text(target, '{"new": "state"}\n')

            self.assertEqual(old, target.read_text(encoding="utf-8"))
            self.assertEqual(["state.json"], [p.name for p in root.iterdir()])

    def test_replace_retries_permission_error_then_succeeds(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "state.json"
            real_replace = os.replace
            calls = 0

            def flaky_replace(src, dst):
                nonlocal calls
                calls += 1
                if calls < 3:
                    raise PermissionError("simulated Windows reader lock")
                return real_replace(src, dst)

            with mock.patch("surgeon.atomic.os.replace", side_effect=flaky_replace), \
                    mock.patch("surgeon.atomic.time.sleep") as sleep:
                atomic_write_text(target, "new\n")

            self.assertEqual(3, calls)
            self.assertEqual(2, sleep.call_count)
            self.assertEqual("new\n", target.read_text(encoding="utf-8"))

    def test_replace_permission_error_cleans_temp_and_raises(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "state.json"
            target.write_text("old\n", encoding="utf-8")

            with mock.patch("surgeon.atomic.os.replace",
                            side_effect=PermissionError("still locked")) as replace, \
                    mock.patch("surgeon.atomic.time.sleep"):
                with self.assertRaisesRegex(PermissionError, "still locked"):
                    atomic_write_text(target, "new\n")

            self.assertEqual(5, replace.call_count)
            self.assertEqual("old\n", target.read_text(encoding="utf-8"))
            self.assertEqual(["state.json"], [p.name for p in root.iterdir()])

    def test_concurrent_readers_never_parse_a_partial_file(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "state.json"
            padding = "x" * 4096
            target.write_text(json.dumps({"version": 0, "padding": padding}),
                              encoding="utf-8")
            start = threading.Barrier(4)  # writer + three readers
            done = threading.Event()
            errors = []

            def valid(obj):
                return (isinstance(obj, dict)
                        and isinstance(obj.get("version"), int)
                        and obj.get("padding") == padding)

            def reader():
                start.wait()
                while not done.is_set():
                    try:
                        obj = json.loads(target.read_text(encoding="utf-8"))
                        if not valid(obj):
                            errors.append(f"mismatched content: {obj!r}")
                    except PermissionError:
                        # On Windows NTFS, opening the target during an active
                        # os.replace() can raise a sharing PermissionError
                        # instead of yielding partial bytes.
                        if os.name != "nt":
                            errors.append("reader hit unexpected PermissionError")
                    except Exception as e:
                        errors.append(f"reader saw invalid file: {e}")

            def writer():
                try:
                    start.wait()
                    deadline = time.monotonic() + 2.0
                    for version in range(1, 80):
                        if os.name == "nt" and writer_permission_errors and time.monotonic() >= deadline:
                            break
                        try:
                            atomic_write_text(
                                target,
                                json.dumps({"version": version, "padding": padding}))
                        except PermissionError:
                            # On Windows, Python's open() omits FILE_SHARE_DELETE,
                            # so tight-loop concurrent readers can hold the target
                            # open across all replace retries. That must remain an
                            # explicit PermissionError without corrupting the target
                            # or leaking temp files.
                            if os.name != "nt":
                                raise
                            writer_permission_errors.append(version)
                except Exception as e:
                    errors.append(f"writer failed: {e}")
                finally:
                    done.set()

            writer_permission_errors = []
            readers = [threading.Thread(target=reader) for _ in range(3)]
            write_thread = threading.Thread(target=writer)
            for thread in readers + [write_thread]:
                thread.start()
            write_thread.join()
            for thread in readers:
                thread.join()

            self.assertEqual([], errors)
            final_obj = json.loads(target.read_text(encoding="utf-8"))
            self.assertTrue(valid(final_obj), f"final file invalid: {final_obj!r}")
            self.assertEqual([target.name], [p.name for p in Path(td).iterdir()])

    def test_replace_retries_past_real_concurrent_reader_lock(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "state.json"
            target.write_text("old\n", encoding="utf-8")
            reader_open = threading.Event()

            def brief_reader():
                with target.open("r", encoding="utf-8") as fh:
                    reader_open.set()
                    time.sleep(0.08)
                    return fh.read()

            reader_thread = threading.Thread(target=brief_reader)
            reader_thread.start()
            self.assertTrue(reader_open.wait(timeout=2.0))
            try:
                atomic_write_text(target, "new\n")
            finally:
                reader_thread.join()

            self.assertEqual("new\n", target.read_text(encoding="utf-8"))
            self.assertEqual([target.name], [p.name for p in Path(td).iterdir()])

    @unittest.skipUnless(os.name == "nt", "Windows native read-only file unlink behavior")
    def test_windows_native_readonly_temp_cleanup_preserves_target(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "state.json"
            target.write_text("old\n", encoding="utf-8")
            real_named_temp = tempfile.NamedTemporaryFile
            created_temps = []

            def readonly_temp(*args, **kwargs):
                tmp = real_named_temp(*args, **kwargs)
                created_temps.append(Path(tmp.name))
                return tmp

            def mark_readonly_then_fail(src, dst):
                Path(src).chmod(stat.S_IREAD)
                raise PermissionError("simulated locked target")

            with mock.patch("surgeon.atomic.tempfile.NamedTemporaryFile",
                            side_effect=readonly_temp), \
                    mock.patch("surgeon.atomic.os.replace",
                               side_effect=mark_readonly_then_fail), \
                    mock.patch("surgeon.atomic.time.sleep"):
                with self.assertRaisesRegex(PermissionError, "simulated locked target"):
                    atomic_write_text(target, "new\n")

            self.assertEqual(1, len(created_temps))
            self.assertFalse(created_temps[0].exists())
            self.assertEqual("old\n", target.read_text(encoding="utf-8"))
            self.assertEqual(["state.json"], [p.name for p in root.iterdir()])


class TestListedWriteSites(unittest.TestCase):
    def test_listed_sites_write_through_atomic_helper_with_same_json_format(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            skill = _write_skill(root)
            real_atomic_write = atomic_write_text

            baseline_path = root / "baseline.json"
            with mock.patch("surgeon.baseline.atomic_write_text",
                            wraps=real_atomic_write) as baseline_spy:
                save_baseline(baseline_path, Report())
            self.assertEqual([str(baseline_path)],
                             [str(c.args[0]) for c in baseline_spy.call_args_list])

            plan = root / "plan.json"
            plan.write_text(json.dumps({"fixes": []}), encoding="utf-8")
            apply_log = root / "apply-log.md"
            test_json = root / "test.json"
            watch_json = root / "watch.json"
            out = io.StringIO()
            with redirect_stdout(out), mock.patch(
                    "surgeon.cli.atomic_write_text",
                    wraps=real_atomic_write) as cli_spy:
                self.assertEqual(0, cli.main([
                    "apply", "--plan", str(plan), "--all", "--log", str(apply_log)
                ]))
                self.assertEqual(0, cli.main([
                    "test", str(skill), "--json", str(test_json)
                ]))
                self.assertEqual(0, cli.main([
                    "watch", str(skill), "--json", str(watch_json)
                ]))

            self.assertEqual(
                [str(apply_log), str(test_json), str(watch_json)],
                [str(c.args[0]) for c in cli_spy.call_args_list])
            self.assertEqual(
                json.dumps({"run": False, "counts": {}, "results": []}, indent=2),
                test_json.read_text(encoding="utf-8"))
            self.assertEqual(
                json.dumps({"results": []}, indent=2),
                watch_json.read_text(encoding="utf-8"))
            json.loads(baseline_path.read_text(encoding="utf-8"))
            self.assertTrue(apply_log.read_text(encoding="utf-8").startswith(
                "# Surgery log - "))

    def test_mid_write_failure_in_baseline_write_preserves_old_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "baseline.json"
            old = '{"surgeon_baseline": 1, "findings": []}\n'
            target.write_text(old, encoding="utf-8")
            real_named_temp = tempfile.NamedTemporaryFile

            def failing_tempfile(*args, **kwargs):
                return _PartialThenFail(real_named_temp(*args, **kwargs))

            with mock.patch("surgeon.atomic.tempfile.NamedTemporaryFile",
                            side_effect=failing_tempfile):
                with self.assertRaisesRegex(OSError, "simulated crash"):
                    save_baseline(target, Report())

            self.assertEqual(old, target.read_text(encoding="utf-8"))
            self.assertEqual(["baseline.json"], [p.name for p in root.iterdir()])


class TestAtomicOutputCompatibility(unittest.TestCase):
    def test_existing_output_symlink_keeps_pointing_at_replaced_referent(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            target = parent / "real.json"
            link = parent / "alias.json"
            target.write_text("old", encoding="utf-8")
            try:
                link.symlink_to(target.name)
            except (NotImplementedError, OSError) as exc:
                self.skipTest(f"symlink creation unavailable: {exc}")

            atomic_write_text(link, "new")
            self.assertTrue(link.is_symlink())
            self.assertEqual(target.read_bytes(), b"new")
            self.assertEqual(link.read_bytes(), b"new")
            self.assertEqual(set(parent.iterdir()), {target, link})

    def test_failed_cleanup_keeps_original_write_error_visible(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            target = parent / "existing.json"
            target.write_text("old", encoding="utf-8")

            with mock.patch("surgeon.atomic.os.fsync", side_effect=OSError("original write failure")), \
                    mock.patch("surgeon.atomic.Path.unlink", side_effect=PermissionError("cleanup failed")):
                with self.assertRaisesRegex(OSError, "original write failure") as error:
                    atomic_write_text(target, "new")

            self.assertIsInstance(error.exception.__cause__, PermissionError)
            self.assertEqual(target.read_bytes(), b"old")
            leftovers = list(parent.glob(".surgeon-*.tmp"))
            self.assertEqual(len(leftovers), 1)
            leftovers[0].unlink()


    def test_windows_cleanup_only_clears_attributes_on_its_temporary_file(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = Path(directory)
            target = parent / "existing.json"
            target.write_text("old", encoding="utf-8")
            real_unlink = Path.unlink
            real_chmod = Path.chmod
            remove_attempts = []
            attribute_changes = []

            def remove(path):
                self.assertNotEqual(path, target)
                remove_attempts.append(path)
                if len(remove_attempts) == 1:
                    raise PermissionError("simulated read-only temp")
                real_unlink(path)

            def chmod(path, mode):
                attribute_changes.append((path, mode))
                real_chmod(path, mode)

            with mock.patch("surgeon.atomic._WINDOWS", True), \
                    mock.patch("surgeon.atomic.os.replace", side_effect=PermissionError("destination busy")), \
                    mock.patch("surgeon.atomic.time.sleep"), \
                    mock.patch.object(Path, "unlink", new=remove), \
                    mock.patch.object(Path, "chmod", new=chmod):
                with self.assertRaisesRegex(PermissionError, "destination busy"):
                    atomic_write_text(target, "new")

            self.assertEqual(len(remove_attempts), 2)
            self.assertEqual(remove_attempts[0], remove_attempts[1])
            self.assertEqual(attribute_changes, [(remove_attempts[0], stat.S_IREAD | stat.S_IWRITE)])
            self.assertEqual(target.read_bytes(), b"old")
            self.assertEqual(set(parent.iterdir()), {target})


class TestRemainingCliAtomicWrites(unittest.TestCase):
    @staticmethod
    def _write_fixable_skill(root: Path) -> Path:
        skill = root / "skills" / "demo-dir"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            "---\n"
            "name: wrong-name\n"
            "description: Use when testing atomic writes.\n"
            "---\n"
            "body\n",
            encoding="utf-8")
        return skill

    def test_remaining_cli_outputs_route_through_atomic_helper(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            skill = self._write_fixable_skill(root)
            real_atomic = atomic_write_text
            scan_plan = root / "scan-plan.json"
            scan_md = root / "scan.md"
            scan_json = root / "scan.json"
            fix_log = root / "fix-log.md"
            tailor_plan = root / "tailor-plan.json"
            cov_json = root / "coverage.json"
            out = io.StringIO()
            with redirect_stdout(out), \
                    mock.patch("surgeon.cli.atomic_write_text", wraps=real_atomic) as spy, \
                    mock.patch("builtins.input", return_value="q"):
                self.assertEqual(0, cli.main([
                    "scan", str(skill), "--no-semantic", "--ci",
                    "--plan", str(scan_plan), "--md", str(scan_md), "--json", str(scan_json),
                ]))
                self.assertEqual(0, cli.main([
                    "fix", str(skill), "--no-semantic", "--log", str(fix_log),
                ]))
                self.assertIn(cli.main([
                    "tailor", str(skill), "--plan", str(tailor_plan),
                ]), (0, 1))
                self.assertEqual(0, cli.main([
                    "coverage", str(skill), "--no-semantic", "--json", str(cov_json),
                ]))

            written = [str(c.args[0]) for c in spy.call_args_list]
            self.assertEqual([
                str(scan_plan), str(scan_md), str(scan_json),
                str(fix_log), str(tailor_plan), str(cov_json),
            ], written)
            for p in (scan_plan, scan_json, tailor_plan, cov_json):
                json.loads(p.read_text(encoding="utf-8"))
            self.assertTrue(scan_md.read_text(encoding="utf-8").strip())
            self.assertTrue(fix_log.read_text(encoding="utf-8").startswith("# Surgery log - "))

    def test_mid_write_failure_at_remaining_cli_sites_preserves_old_and_absent_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            skill = self._write_fixable_skill(root)
            real_named_temp = tempfile.NamedTemporaryFile

            def failing_tempfile(*args, **kwargs):
                return _PartialThenFail(real_named_temp(*args, **kwargs))

            cases = [
                ("scan_plan", "scan-plan.json", lambda p: [
                    "scan", str(skill), "--no-semantic", "--ci", "--plan", str(p)]),
                ("scan_md", "scan.md", lambda p: [
                    "scan", str(skill), "--no-semantic", "--ci",
                    "--plan", str(root / "ok-plan.json"), "--md", str(p)]),
                ("scan_json", "scan.json", lambda p: [
                    "scan", str(skill), "--no-semantic", "--ci",
                    "--plan", str(root / "ok-plan.json"), "--json", str(p)]),
                ("fix_log", "fix-log.md", lambda p: [
                    "fix", str(skill), "--no-semantic", "--log", str(p)]),
                ("tailor_plan", "tailor-plan.json", lambda p: [
                    "tailor", str(skill), "--plan", str(p)]),
                ("coverage_json", "coverage.json", lambda p: [
                    "coverage", str(skill), "--no-semantic", "--json", str(p)]),
            ]
            for label, filename, argv_fn in cases:
                for had_existing in (True, False):
                    with self.subTest(site=label, existing=had_existing):
                        case_dir = root / f"{label}-{had_existing}"
                        case_dir.mkdir()
                        target = case_dir / filename
                        old = '{"old": true}\n'
                        if had_existing:
                            target.write_text(old, encoding="utf-8")
                        argv = argv_fn(target)
                        # Ensure auxiliary plan writes stay outside case_dir for scan_md/scan_json.
                        with redirect_stdout(io.StringIO()), \
                                mock.patch("builtins.input", return_value="q"), \
                                mock.patch("surgeon.atomic.tempfile.NamedTemporaryFile",
                                           side_effect=lambda *a, **kw: failing_tempfile(*a, **kw)
                                           if kw.get("dir") == case_dir else real_named_temp(*a, **kw)):
                            with self.assertRaisesRegex(OSError, "simulated crash"):
                                cli.main(argv)
                        if had_existing:
                            self.assertEqual(old, target.read_text(encoding="utf-8"))
                            self.assertEqual([filename], [p.name for p in case_dir.iterdir()])
                        else:
                            self.assertFalse(target.exists())
                            self.assertEqual([], list(case_dir.iterdir()))


if __name__ == "__main__":
    unittest.main()

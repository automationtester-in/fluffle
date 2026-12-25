"""Config parsing, the hourly ledger, the run index, locking, and report-path safety."""

from __future__ import annotations

import csv
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fluffle.config import ConfigError, parse_config
from fluffle.state import WINDOW_SECONDS, State, file_lock
from tests.support import toml_settings


class ConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        (self.base / "code").mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, text: str) -> Path:
        path = self.base / "config.toml"
        path.write_text(text, encoding="utf-8")
        return path

    def test_parses_valid_config(self) -> None:
        cfg = parse_config(self.write('root = "code"\n[profiles.a]\nreviews-per-hour = 3\nrepos = ["projects/x"]\n'))
        self.assertEqual(cfg.profiles["a"].limit, 3)
        self.assertEqual(cfg.repos["projects/x"].profile, "a")
        self.assertEqual(cfg.root, (self.base / "code").resolve())

    def test_converted_settings_parse_to_the_same_config(self) -> None:
        cfg = parse_config(self.write(toml_settings("root code\nprofile a 3\nrepo projects/x a\n")))
        self.assertEqual(cfg.profiles["a"].limit, 3)
        self.assertEqual(cfg.repos["projects/x"].profile, "a")

    def test_comments_and_blank_lines_are_ignored(self) -> None:
        cfg = parse_config(self.write('# note\n\nroot = "code"\n\n  [profiles.a]  \nreviews-per-hour = 1\n# more\n'))
        self.assertIn("a", cfg.profiles)
        self.assertEqual(cfg.profiles["a"].limit, 1)

    def test_rejects_unsafe_repository_paths(self) -> None:
        for bad in ["../escape", "/abs/path", "C:\\\\x", "a/../../b", "."]:
            with self.subTest(path=bad):
                with self.assertRaises(ConfigError):
                    parse_config(self.write(f'root = "code"\n[profiles.a]\nreviews-per-hour = 3\nrepos = ["{bad}"]\n'))

    def test_rejects_bad_profiles(self) -> None:
        cases = {
            "bad name": 'root = "code"\n[profiles."bad.name"]\nreviews-per-hour = 3\n',
            "zero limit": 'root = "code"\n[profiles.a]\nreviews-per-hour = 0\n',
            "non-number limit": 'root = "code"\n[profiles.a]\nreviews-per-hour = "many"\n',
            "missing limit": 'root = "code"\n[profiles.a]\n',
            "duplicate": 'root = "code"\n[profiles.a]\nreviews-per-hour = 1\n[profiles.a]\nreviews-per-hour = 2\n',
        }
        for label, text in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(ConfigError):
                    parse_config(self.write(text))

    def test_requires_existing_root(self) -> None:
        with self.assertRaisesRegex(ConfigError, "missing root"):
            parse_config(self.write("[profiles.a]\nreviews-per-hour = 1\n"))
        with self.assertRaisesRegex(
            ConfigError, "root directory does not exist: .*`fluffle --config .* root set FOLDER`"
        ):
            parse_config(self.write('root = "missing-dir"\n[profiles.a]\nreviews-per-hour = 1\n'))

    def test_rejects_unknown_settings_and_duplicate_mappings(self) -> None:
        with self.assertRaisesRegex(ConfigError, "unknown setting 'mystery'"):
            parse_config(self.write('root = "code"\nmystery = 1\n'))
        with self.assertRaisesRegex(ConfigError, "listed twice under"):
            parse_config(self.write('root = "code"\n[profiles.a]\nreviews-per-hour = 1\nrepos = ["x", "x"]\n'))


class StateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state = State(Path(self._tmp.name) / "state")
        self.state.ensure_profile("a")
        self.now = 1_000_000.0

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_ledger(self, stamps: list[int]) -> None:
        path = self.state.review_dir("a") / ".ledger"
        path.write_text("".join(f"{s}\n" for s in stamps), encoding="utf-8")

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_first_write_creates_private_directories_under_a_permissive_umask(self) -> None:
        previous = os.umask(0)
        self.addCleanup(os.umask, previous)
        state = State(Path(self._tmp.name) / "fresh" / "state")
        state.ensure_profile("a")
        state.mark_running("req-1", {"status": "waiting"})
        with state.transition():
            pass
        state.append_run({"request_id": "req-1", "profile": "a"})
        for directory in (
            state.root.parent,
            state.root,
            state.secrets_dir / "a" / "home",
            state.data_dir / "a",
            state.running_dir(),
        ):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700, directory)
        self.assertEqual((state.running_dir() / "req-1.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(state.runs_csv.stat().st_mode & 0o777, 0o600)

    def test_evidence_is_private_and_legacy_or_damaged_records_are_missing(self) -> None:
        self.state.write_evidence("review-1", {"provider": "coderabbit"})
        path = self.state.data_dir / "evidence" / "review-1.json"
        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.state.read_evidence("review-1"), {"provider": "coderabbit"})
        self.assertIsNone(self.state.read_evidence("../review-1"))
        self.assertIsNone(self.state.read_evidence("old-run"))
        path.write_text("[]", encoding="utf-8")
        self.assertIsNone(self.state.read_evidence("review-1"))
        with mock.patch.object(os, "replace", side_effect=OSError("disk")):
            self.state.write_evidence("review-2", {"provider": "coderabbit"})
        self.assertIsNone(self.state.read_evidence("review-2"))
        self.assertFalse(path.with_name("review-2.tmp").exists())

    def test_window_ignores_stamps_older_than_an_hour(self) -> None:
        now = int(self.now)
        self.write_ledger([now - WINDOW_SECONDS - 10, now - 2000, now - 100])
        self.assertEqual(len(self.state.window_stamps("a", self.now)), 2)

    def test_next_slot_is_when_the_oldest_needed_stamp_expires(self) -> None:
        now = int(self.now)
        self.write_ledger([now - 3000, now - 2000, now - 100])
        # Full at limit 3: the oldest stamp must leave the window.
        self.assertEqual(self.state.next_slot("a", 3, self.now), now - 3000 + WINDOW_SECONDS)
        # Limit 2 with 3 used: the second-oldest must leave.
        self.assertEqual(self.state.next_slot("a", 2, self.now), now - 2000 + WINDOW_SECONDS)
        # A free slot needs no wait.
        self.assertIsNone(self.state.next_slot("a", 5, self.now))

    def test_missing_or_junk_ledger_counts_as_empty(self) -> None:
        self.assertEqual(self.state.window_stamps("a", self.now), [])
        (self.state.review_dir("a") / ".ledger").write_text("garbage\n\n", encoding="utf-8")
        self.assertEqual(self.state.window_stamps("a", self.now), [])

    def test_ledger_reads_reservation_ids_and_legacy_stamps(self) -> None:
        (self.state.review_dir("a") / ".ledger").write_text(
            f"{int(self.now)} reservation-1\n{int(self.now) + 1}\n", encoding="utf-8"
        )
        self.assertEqual(self.state.ledger_stamps("a"), [int(self.now), int(self.now) + 1])

    def test_run_index_round_trips_awkward_values(self) -> None:
        row = {
            "request_id": "id-1",
            "started_at_utc": "2026-01-01T00:00:00Z",
            "finished_at_utc": "2026-01-01T00:01:00Z",
            "profile": "a",
            "repository": "projects/x",
            "branch": 'feature/"quoted", with comma',
            "output_path": "",
            "exit_code": "1",
            "result": "failure",
        }
        self.state.append_run(row)
        self.state.append_run({**row, "request_id": "id-2"})
        runs = self.state.read_runs()
        self.assertEqual([r["request_id"] for r in runs], ["id-1", "id-2"])
        self.assertEqual(runs[0]["branch"], row["branch"])
        self.assertEqual([r["request_id"] for r in self.state.read_runs(last=1)], ["id-2"])
        self.assertEqual(self.state.read_runs(last=0), [])
        self.assertEqual(len(self.state.read_runs(last=10**100)), 2)

    def test_find_run_stops_at_first_match_and_preserves_csv_fields(self) -> None:
        self.assertIsNone(self.state.find_run("target"))
        self.state.append_run({"request_id": "other", "repository": "first\r\nline"})
        self.state.append_run({"request_id": "target", "branch": 'fix,"quoted"\r\nnext'})
        self.state.append_run({"request_id": "target", "branch": "later"})
        expected = self.state.read_runs()[1]
        self.assertIsNone(self.state.find_run("missing"))
        self.addCleanup(csv.field_size_limit, csv.field_size_limit(1000))
        with self.state.runs_csv.open("a", encoding="utf-8") as fh:
            fh.write("x" * 1001)  # Parsing this row would raise csv.Error.
        self.assertEqual(self.state.find_run("target"), expected)

    def test_append_recovers_an_empty_run_index(self) -> None:
        self.state.data_dir.mkdir(parents=True, exist_ok=True)
        self.state.runs_csv.touch()
        self.state.append_run({"request_id": "first", "result": "success"})
        self.state.append_run({"request_id": "second", "result": "skipped"})
        self.assertEqual(
            [(row["request_id"], row["result"]) for row in self.state.read_runs()],
            [("first", "success"), ("second", "skipped")],
        )

    def test_report_paths_must_stay_inside_data(self) -> None:
        report = self.state.review_dir("a") / "rid.txt"
        report.write_text("ok", encoding="utf-8")
        self.assertEqual(self.state.report_file("data/a/rid.txt"), report.resolve())
        self.assertIsNone(self.state.report_file("../secrets/a/home/x"))
        self.assertIsNone(self.state.report_file("/etc/hosts"))
        self.assertIsNone(self.state.report_file(""))
        self.assertIsNone(self.state.report_file("data/a/missing.txt"))

    def test_lock_keeps_the_same_file_and_never_reclaims_an_active_lock(self) -> None:
        lock = self.state.data_dir / ".test.lock"
        with file_lock(lock):
            old = time.time() - 10_000
            os.utime(lock, (old, old))
            with self.assertRaises(TimeoutError):
                with file_lock(lock, timeout=0.2):
                    self.fail("acquired a lock already held by another descriptor")
        self.assertEqual(int(lock.stat().st_mtime), int(old))
        with file_lock(lock):
            self.assertTrue(lock.exists())


if __name__ == "__main__":
    unittest.main()

"""Concurrent runs for different profiles must not corrupt shared state.

Each review has its own container, credentials, and ledger, so they cannot interfere with each
other. The one shared file is the run index, which every run appends to. These tests check that
concurrent appends never lose or interleave rows, and that two runs for different profiles can
be prepared at the same time without sharing paths.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from fluffle.config import parse_config
from fluffle.state import State, file_lock, make_request_id
from tests.support import toml_settings


def _row(index: int, profile: str) -> dict[str, str]:
    return {
        "request_id": f"{profile}-{index}",
        "started_at_utc": "2026-01-01T00:00:00Z",
        "finished_at_utc": "2026-01-01T00:00:01Z",
        "profile": profile,
        "repository": f"projects/repo-{index}",
        "branch": 'feature/"quoted", with comma',
        "output_path": "",
        "exit_code": "0",
        "result": "success",
    }


class ConcurrentRunIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = State(Path(self._tmp.name) / "state")

    def test_parallel_appends_from_different_profiles_keep_every_row_intact(self) -> None:
        writers = 8
        per_writer = 25
        errors: list[BaseException] = []

        def write(profile: str) -> None:
            try:
                for i in range(per_writer):
                    self.state.append_run(_row(i, profile))
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)

        threads = [threading.Thread(target=write, args=(f"team-{n}",)) for n in range(writers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        rows = self.state.read_runs()
        self.assertEqual(len(rows), writers * per_writer)
        self.assertEqual(len({r["request_id"] for r in rows}), writers * per_writer)
        for row in rows:
            self.assertEqual(row["branch"], 'feature/"quoted", with comma')

    def test_request_ids_are_unique_across_back_to_back_runs(self) -> None:
        ids = {make_request_id() for _ in range(500)}
        self.assertEqual(len(ids), 500)

    def test_lock_excludes_other_processes_and_recovers_after_process_exit(self) -> None:
        lock = self.state.root / "process.lock"
        script = (
            "import os, sys; from pathlib import Path; from fluffle.state import file_lock\n"
            "try:\n"
            "    with file_lock(Path(sys.argv[1]), timeout=0):\n"
            "        os._exit(0)\n"
            "except TimeoutError:\n"
            "    sys.exit(75)\n"
        )
        command = [sys.executable, "-c", script, str(lock)]
        with file_lock(lock):
            self.assertEqual(subprocess.run(command, timeout=10).returncode, 75)
        self.assertEqual(subprocess.run(command, timeout=10).returncode, 0)
        with file_lock(lock):
            self.assertTrue(lock.exists())

    def test_profiles_have_separate_ledgers_and_credential_homes(self) -> None:
        self.state.ensure_profile("team-a")
        self.state.ensure_profile("team-b")
        self.assertNotEqual(self.state.auth_home("team-a"), self.state.auth_home("team-b"))
        self.assertNotEqual(self.state.review_dir("team-a"), self.state.review_dir("team-b"))
        (self.state.review_dir("team-a") / ".ledger").write_text("1\n", encoding="utf-8")
        self.assertEqual(self.state.window_stamps("team-b"), [])

    def test_config_allows_several_profiles_with_their_own_repositories(self) -> None:
        base = Path(self._tmp.name)
        (base / "code").mkdir()
        conf = base / "config.toml"
        conf.write_text(
            toml_settings(
                f"root {base / 'code'}\nprofile team-a 3\nprofile team-b 3\n"
                "repo projects/one team-a\nrepo projects/two team-b\n"
            ),
            encoding="utf-8",
        )
        cfg = parse_config(conf)
        self.assertEqual(cfg.repos["projects/one"].profile, "team-a")
        self.assertEqual(cfg.repos["projects/two"].profile, "team-b")


if __name__ == "__main__":
    unittest.main()

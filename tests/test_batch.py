"""Parallel batches: job parsing, per-profile concurrency limits, and interrupted-run cleanup wiring."""

from __future__ import annotations

import threading
import time
import unittest
from unittest import mock

from fluffle import batch
from fluffle.batch import Job, parse_jobs, run_batch
from fluffle.config import ConfigError


class ParseTests(unittest.TestCase):
    def test_parses_repo_profile_override_and_review_options(self) -> None:
        jobs = parse_jobs("# comment\n\n/a/one --uncommitted\n/a/two --profile team-b --base main\n")
        self.assertEqual(jobs[0], Job(repo="/a/one", profile_override=None, review_args=("--uncommitted",)))
        self.assertEqual(jobs[1], Job(repo="/a/two", profile_override="team-b", review_args=("--base", "main")))

    def test_windows_paths_keep_backslashes_and_quoted_paths_keep_spaces(self) -> None:
        with mock.patch.object(batch, "os", mock.Mock(name="windows_os")) as platform:
            platform.name = "nt"
            jobs = parse_jobs(
                r"C:\projects\service --base main"
                + "\n"
                + r'\\build-share\team\service --profile team-b --dir "apps/my service"'
            )
        self.assertEqual(jobs[0], Job(r"C:\projects\service", None, ("--base", "main")))
        self.assertEqual(
            jobs[1],
            Job(
                repo=r"\\build-share\team\service", profile_override="team-b", review_args=("--dir", "apps/my service")
            ),
        )

    def test_posix_jobs_still_accept_backslash_escapes(self) -> None:
        with mock.patch.object(batch, "os", mock.Mock(name="posix_os")) as platform:
            platform.name = "posix"
            jobs = parse_jobs(r"/projects/my\ service --base main")
        self.assertEqual(jobs, [Job("/projects/my service", None, ("--base", "main"))])

    def test_bad_lines_are_configuration_errors(self) -> None:
        with self.assertRaises(ConfigError):
            parse_jobs('/a/one "unterminated\n')
        with self.assertRaises(ConfigError):
            parse_jobs("/a/one --profile\n")


class ConcurrencyTests(unittest.TestCase):
    def _run(self, jobs, limit, workers):
        lock = threading.Lock()
        active = {"now": 0, "peak": 0}

        def run_one(job):
            with lock:
                active["now"] += 1
                active["peak"] = max(active["peak"], active["now"])
            time.sleep(0.05)
            with lock:
                active["now"] -= 1
            return 0 if job.repo != "fail" else 1

        results = run_batch(
            jobs,
            profile_of=lambda job: job.profile_override or "team-a",
            limit_of=lambda name: limit[name],
            run_one=run_one,
            max_workers=workers,
        )
        return results, active["peak"]

    def test_one_profile_runs_up_to_its_allowance_at_once(self) -> None:
        jobs = [Job(f"r{i}", None, ()) for i in range(6)]
        results, peak = self._run(jobs, {"team-a": 3}, workers=10)
        self.assertEqual(len(results), 6)
        self.assertEqual(peak, 3)

    def test_different_profiles_run_at_the_same_time(self) -> None:
        jobs = [Job("a1", "team-a", ()), Job("a2", "team-a", ()), Job("b1", "team-b", ()), Job("b2", "team-b", ())]
        results, peak = self._run(jobs, {"team-a": 2, "team-b": 2}, workers=4)
        self.assertEqual(peak, 4)
        self.assertEqual([rc for _, rc in results], [0, 0, 0, 0])

    def test_results_keep_job_order_and_exit_codes(self) -> None:
        jobs = [Job("ok", None, ()), Job("fail", None, ())]
        results, _ = self._run(jobs, {"team-a": 2}, workers=2)
        self.assertEqual([(job.repo, rc) for job, rc in results], [("ok", 0), ("fail", 1)])


if __name__ == "__main__":
    unittest.main()

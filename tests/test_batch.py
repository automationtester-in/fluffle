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
    def test_free_profile_starts_while_first_job_runs_and_summary_keeps_input_order(self) -> None:
        jobs = parse_jobs("a1 --profile a\na2 --profile a\nb1 --profile b")
        both_running = threading.Barrier(2, timeout=5)

        def run_one(job):
            if job.repo != "a2":
                both_running.wait()
            return {"a1": 0, "a2": 76, "b1": 1}[job.repo]

        results = run_batch(
            jobs, profile_of=lambda job: job.profile_override, limit_of=lambda _: 1, run_one=run_one, max_workers=2
        )
        self.assertEqual(results, [(jobs[0], 0), (jobs[1], 76), (jobs[2], 1)])

    def test_interrupt_preserves_finished_results_and_skips_blocked_and_eligible_jobs(self) -> None:
        jobs = parse_jobs("done\na1\na2\nb1")
        cancel = threading.Event()
        started = threading.Event()
        calls = []

        def run_one(job):
            calls.append(job.repo)
            if job.repo == "done":
                return 76
            started.set()
            self.assertTrue(cancel.wait(5))
            return 130

        def interrupt():
            self.assertTrue(started.wait(5))
            raise KeyboardInterrupt

        with mock.patch("concurrent.futures.Future.result", side_effect=interrupt):
            results = run_batch(
                jobs,
                profile_of=lambda job: job.repo[0],
                limit_of=lambda _: 1,
                run_one=run_one,
                max_workers=1,
                cancellation=cancel,
            )
        self.assertEqual(calls, ["done", "a1"])
        self.assertEqual([code for _, code in results], [76, 130, 130, 130])

    def test_workers_are_reused_across_queues_and_duplicate_jobs(self) -> None:
        jobs = parse_jobs("a\nb\nc\n" * 100)
        pool = batch.ThreadPoolExecutor(max_workers=2)
        with (
            mock.patch.object(batch, "ThreadPoolExecutor", return_value=pool),
            mock.patch.object(pool, "submit", wraps=pool.submit) as submit,
        ):
            results = run_batch(
                jobs, profile_of=lambda job: job.repo, limit_of=lambda _: 2, run_one=lambda _: 0, max_workers=2
            )
        self.assertEqual(submit.call_count, 2)
        self.assertEqual(results, [(job, 0) for job in jobs])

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

    def test_global_limit_caps_available_profile_slots(self) -> None:
        jobs = parse_jobs("a --profile team-a\nb --profile team-b\n" * 3)
        _, peak = self._run(jobs, {"team-a": 3, "team-b": 3}, workers=2)
        self.assertEqual(peak, 2)

    def test_one_worker_rotates_profiles_in_fifo_order(self) -> None:
        jobs = parse_jobs("a1\na2\nb1\nb2")
        calls = []

        def run_one(job):
            calls.append(job.repo)
            return 0

        run_batch(jobs, profile_of=lambda job: job.repo[0], limit_of=lambda _: 2, run_one=run_one, max_workers=1)
        self.assertEqual(calls, ["a1", "b1", "a2", "b2"])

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

    def test_run_one_exception_records_failure_and_keeps_worker_alive(self) -> None:
        jobs = parse_jobs("a1\na2\nb1")
        calls = []

        def run_one(job):
            calls.append(job.repo)
            if job.repo == "a1":
                raise RuntimeError("boom")
            return 0

        results = run_batch(
            jobs,
            profile_of=lambda job: job.repo[0],
            limit_of=lambda _: 1,
            run_one=run_one,
            max_workers=1,
        )
        self.assertEqual(calls, ["a1", "b1", "a2"])
        self.assertEqual([(job.repo, rc) for job, rc in results], [("a1", 1), ("a2", 0), ("b1", 0)])


if __name__ == "__main__":
    unittest.main()

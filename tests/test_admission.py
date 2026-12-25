"""Tests for host resource probes and review admission."""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest import mock

from fluffle import admission


class AdmissionTests(unittest.TestCase):
    def test_admission_holds_and_releases_slot(self) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(admission, "host_resources", return_value={"cpu_percent": None, "available_mb": None}),
        ):
            manager = admission.admit(Path(directory), 1, 80, 100)
            self.assertTrue(manager.__enter__())
            self.assertTrue((Path(directory) / "admission-0.lock").exists())
            manager.__exit__(None, None, None)

    def test_waits_for_cpu_once_then_enters(self) -> None:
        samples = iter(
            [
                {"cpu_percent": 90.0, "available_mb": 500},
                {"cpu_percent": 10.0, "available_mb": 500},
            ]
        )
        stderr = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(admission, "host_resources", side_effect=lambda: next(samples)),
            mock.patch.object(admission.time, "sleep"),
            contextlib.redirect_stderr(stderr),
        ):
            with admission.admit(Path(directory), 1, 80, 100) as entered:
                self.assertTrue(entered)
        self.assertEqual(stderr.getvalue().count("Waiting for host CPU"), 1)

    def test_cleanup_failure_reserves_only_the_affected_slot(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(admission.docker, "remove_scanner", side_effect=[False, True]),
            mock.patch.object(admission, "host_resources", return_value={"cpu_percent": 1, "available_mb": 500}),
        ):
            root = Path(directory)
            marker = root / "admission-0.scanner"
            marker.write_text("fluffle-check-" + "a" * 32)
            with admission.admit(root, 2, 80, 100) as slot:
                self.assertEqual(slot, root / "admission-1.scanner")
                self.assertTrue(marker.exists())
            with admission.admit(root, 2, 80, 100) as slot:
                self.assertEqual(slot, marker)
                self.assertFalse(marker.exists())

    def test_cancellation_after_failed_cleanup_skips_remaining_slots(self) -> None:
        event = Event()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / "admission-0.scanner"
            marker.write_text("fluffle-check-" + "c" * 32)

            def fail_cleanup(_name: str, _host: str) -> bool:
                event.set()
                return False

            with mock.patch.object(admission.docker, "remove_scanner", side_effect=fail_cleanup) as remove:
                with admission.admit(root, 16, 80, 100, event) as slot:
                    self.assertIsNone(slot)
            remove.assert_called_once_with("fluffle-check-" + "c" * 32, admission.docker.DEFAULT_SCANNER_HOST)
            self.assertTrue(marker.exists())
            self.assertFalse((root / "admission-1.lock").exists())

    def test_cleanup_uses_the_docker_that_the_scanner_ran_on(self):
        name, host = "fluffle-check-" + "d" * 32, "unix:///Users/you/é/a b%20c/docker.sock"
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(admission.docker, "remove_scanner", return_value=True) as remove,
            mock.patch.object(admission, "host_resources", return_value={"cpu_percent": 1, "available_mb": 500}),
        ):
            marker = Path(directory) / "admission-0.scanner"
            marker.write_text(f"{name}\nunix:///Users/you/%C3%A9/a%20b%2520c/docker.sock", encoding="ascii")
            with admission.admit(Path(directory), 1, 80, 100) as slot:
                self.assertEqual(slot, marker)
        remove.assert_called_once_with(name, host)

    def test_unconfirmed_cleanup_explains_wait_and_allows_stop(self):
        event = Event()
        stderr = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(admission.docker, "remove_scanner", return_value=False),
            mock.patch.object(event, "wait", side_effect=lambda _: event.set()),
            contextlib.redirect_stderr(stderr),
        ):
            root = Path(directory)
            marker = root / "admission-0.scanner"
            marker.write_text("fluffle-check-" + "b" * 32)
            with admission.admit(root, 1, 80, 100, event) as slot:
                self.assertIsNone(slot)
            self.assertIn("scanner cleanup", stderr.getvalue())
            self.assertTrue(marker.exists())

    def test_waits_for_memory(self) -> None:
        samples = iter(
            [
                {"cpu_percent": 1.0, "available_mb": 20},
                {"cpu_percent": 1.0, "available_mb": 200},
            ]
        )
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(admission, "host_resources", side_effect=lambda: next(samples)),
            mock.patch.object(admission.time, "sleep"),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            with admission.admit(Path(directory), 1, 80, 100) as entered:
                self.assertTrue(entered)

    def test_cancellation_before_slot_yields_false(self) -> None:
        event = Event()
        event.set()
        with tempfile.TemporaryDirectory() as directory:
            with admission.admit(Path(directory), 1, 80, 100, event) as entered:
                self.assertFalse(entered)

    def test_stop_during_resource_probe_releases_slot_without_launching(self):
        event = Event()

        def probe():
            event.set()
            return {"cpu_percent": 1, "available_mb": 500}

        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(admission, "host_resources", side_effect=probe),
        ):
            with admission.admit(Path(directory), 1, 80, 100, event) as entered:
                self.assertFalse(entered)
            with admission.admit(Path(directory), 1, 80, 100) as entered:
                self.assertTrue(entered)

    def test_cpu_and_memory_are_named_together(self) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(admission, "host_resources", return_value={"cpu_percent": 99.0, "available_mb": 1}),
            mock.patch.object(admission.time, "sleep", side_effect=lambda _: None),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            event = Event()

            def cancel(_interval: float) -> bool:
                event.set()
                return True

            with mock.patch.object(event, "wait", side_effect=cancel):
                with admission.admit(Path(directory), 1, 80, 100, event) as entered:
                    self.assertFalse(entered)


class HostResourceTests(unittest.TestCase):
    def test_unknown_platform_returns_unknown_values(self) -> None:
        with mock.patch.object(admission.sys, "platform", "win32"):
            self.assertEqual(admission.host_resources(), {"cpu_percent": None, "available_mb": None})

    def test_linux_probe_handles_malformed_proc_data(self) -> None:
        with (
            mock.patch.object(admission.sys, "platform", "linux"),
            mock.patch.object(Path, "read_text", side_effect=ValueError),
            mock.patch.object(admission.time, "sleep"),
        ):
            self.assertEqual(admission.host_resources(), {"cpu_percent": None, "available_mb": None})

    def test_linux_probe_parses_values(self) -> None:
        stat = iter(["cpu 1 2 3 4 5 6 7 8", "cpu 2 3 4 6 5 6 7 8"])

        def read(path: Path, *args: object, **kwargs: object) -> str:
            return next(stat) if path.as_posix() == "/proc/stat" else "MemAvailable: 2048 kB\n"

        with (
            mock.patch.object(admission.sys, "platform", "linux"),
            mock.patch.object(Path, "read_text", autospec=True, side_effect=read),
            mock.patch.object(admission.time, "sleep"),
        ):
            result = admission.host_resources()
        self.assertEqual(result["available_mb"], 2)
        self.assertIsNotNone(result["cpu_percent"])

    def test_linux_probe_zero_delta_and_missing_memory_field(self) -> None:
        responses = iter(["cpu 1 2 3 4", "cpu 1 2 3 4", "Other: 4 kB\n"])
        with (
            mock.patch.object(admission.sys, "platform", "linux"),
            mock.patch.object(Path, "read_text", autospec=True, side_effect=lambda *_a, **_k: next(responses)),
            mock.patch.object(admission.time, "sleep"),
        ):
            self.assertEqual(admission.host_resources(), {"cpu_percent": None, "available_mb": None})

    def test_linux_probe_excludes_guest_counters_from_total(self) -> None:
        responses = iter(
            [
                "cpu 1 2 3 4 5 6 7 8 9 10",
                "cpu 61 2 3 44 5 6 7 8 69 10",
                "MemAvailable: 2048 kB\n",
            ]
        )
        with (
            mock.patch.object(admission.sys, "platform", "linux"),
            mock.patch.object(Path, "read_text", autospec=True, side_effect=lambda *_a, **_k: next(responses)),
            mock.patch.object(admission.time, "sleep"),
        ):
            self.assertEqual(admission.host_resources(), {"cpu_percent": 60.0, "available_mb": 2})

    def test_macos_probe_parses_and_bounds_commands(self) -> None:
        def run(args: list[str], **kwargs: object) -> mock.Mock:
            self.assertEqual(kwargs["timeout"], admission.PROBE_TIMEOUT_SECONDS)
            output = (
                "CPU usage: 20% user, 0% sys, 80% idle"
                if args[0] == "top"
                else (
                    " Mach Virtual Memory Statistics: (page size of 4096 bytes)\n Pages free: 256.\n"
                    " Pages inactive: 256.\n Pages speculative: 256.\n"
                )
            )
            return mock.Mock(stdout=output)

        with (
            mock.patch.object(admission.sys, "platform", "darwin"),
            mock.patch.object(admission.subprocess, "run", side_effect=run),
        ):
            result = admission.host_resources()
        self.assertEqual(result, {"cpu_percent": 20.0, "available_mb": 3})

    def test_macos_probe_failures_are_unknown(self) -> None:
        with (
            mock.patch.object(admission.sys, "platform", "darwin"),
            mock.patch.object(admission.subprocess, "run", side_effect=admission.subprocess.TimeoutExpired("top", 2)),
        ):
            self.assertEqual(admission.host_resources(), {"cpu_percent": None, "available_mb": None})

    def test_macos_probe_missing_fields_and_cpu_match(self) -> None:
        def run(args: list[str], **kwargs: object) -> mock.Mock:
            output = "25% idle" if args[0] == "top" else "page size of 4096 bytes\nPages free: 10.\n"
            return mock.Mock(stdout=output)

        with (
            mock.patch.object(admission.sys, "platform", "darwin"),
            mock.patch.object(admission.subprocess, "run", side_effect=run),
        ):
            self.assertEqual(admission.host_resources(), {"cpu_percent": 75.0, "available_mb": None})

    def test_macos_probe_without_idle_match(self) -> None:
        def run(args: list[str], **kwargs: object) -> mock.Mock:
            return mock.Mock(stdout="no idle statistic" if args[0] == "top" else "no memory statistic")

        with (
            mock.patch.object(admission.sys, "platform", "darwin"),
            mock.patch.object(admission.subprocess, "run", side_effect=run),
        ):
            self.assertEqual(admission.host_resources(), {"cpu_percent": None, "available_mb": None})

    def test_admission_waits_when_every_lock_is_taken(self) -> None:
        event = Event()

        def unavailable(_path: Path, timeout: float):
            self.assertEqual(timeout, 0)

            @contextlib.contextmanager
            def locked():
                raise TimeoutError
                yield

            return locked()

        waits = 0

        def cancel(_interval: float) -> bool:
            nonlocal waits
            waits += 1
            if waits == 2:
                event.set()
            return True

        stderr = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(admission, "file_lock", side_effect=unavailable),
            mock.patch.object(event, "wait", side_effect=cancel),
            contextlib.redirect_stderr(stderr),
        ):
            with admission.admit(Path(directory), 1, 80, 100, event) as entered:
                self.assertFalse(entered)
        self.assertIn("parallel review limit", stderr.getvalue())
        self.assertEqual(stderr.getvalue().count("Waiting for"), 1)

    def wait_on_a_taken_slot(self, root: Path, record: str | None, polls: int = 4) -> str:
        """What a second review prints while slot 0 is locked and its record says this."""
        event = Event()
        waits = iter(range(1, polls + 1))
        owner = root / "admission-0.owner"
        if record is not None:
            owner.write_text(record, encoding="utf-8")
        stderr = io.StringIO()
        with (
            admission.file_lock(root / "admission-0.lock", timeout=0),
            mock.patch.object(event, "wait", side_effect=lambda _seconds: next(waits) == polls and event.set()),
            contextlib.redirect_stderr(stderr),
            admission.admit(root, 1, 80, 100, event) as entered,
        ):
            self.assertIsNone(entered)
        self.assertTrue((root / "admission-0.lock").exists())
        self.assertEqual(owner.read_text(encoding="utf-8") if owner.exists() else None, record)
        return stderr.getvalue()

    def test_a_taken_slot_names_the_process_that_holds_it(self) -> None:
        free = {"cpu_percent": 1, "available_mb": 500}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.object(admission, "host_resources", return_value=free):
                with admission.admit(root, 1, 80, 100):
                    record = (root / "admission-0.owner").read_text(encoding="utf-8")
                self.assertFalse((root / "admission-0.owner").exists())
            self.assertEqual(record.partition("\n")[0], str(os.getpid()))
            text = self.wait_on_a_taken_slot(root, record)
            self.assertIn(f"in use by Fluffle process {os.getpid()}) before starting", text)
            self.assertEqual(text.count("Waiting for"), 1)
            # Without a start marker the process ID alone decides.
            self.assertIn(f"process {os.getpid()})", self.wait_on_a_taken_slot(root, f"{os.getpid()}\n"))

    def test_a_start_time_that_cannot_be_read_now_does_not_make_a_holder_unrecognized(self) -> None:
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(admission, "process_started", return_value=None),
        ):
            text = self.wait_on_a_taken_slot(Path(directory), f"{os.getpid()}\nearlier")
        self.assertIn(f"in use by Fluffle process {os.getpid()})", text)

    def test_an_unrecognized_lock_is_explained_and_never_removed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for record in (None, "", "not a process", f"{os.getpid()}\nstarted at another time"):
                with self.subTest(record=record):
                    text = self.wait_on_a_taken_slot(root, record)
                    self.assertIn("Waiting for parallel review limit before starting review... A process that", text)
                    self.assertIn("does not recognize holds", text)
                    self.assertIn(str(root / "admission-0.lock"), text)
                    self.assertIn("never removes such a lock", text)
                    self.assertEqual(text.count("Waiting for"), 1)
            with mock.patch.object(admission, "pid_alive", return_value=False):
                self.assertIn("does not recognize", self.wait_on_a_taken_slot(root, "123\nearlier"))

    def test_a_holder_that_has_not_written_its_record_yet_is_not_called_unrecognized(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(self.wait_on_a_taken_slot(root, None, polls=1), "")

    def wait_on_full_slots(self, looks: list[list[int | None]]) -> list[str]:
        """What a review prints while every slot is taken and each look at the holders finds these processes."""
        slots, event, stderr = len(looks[0]), Event(), io.StringIO()
        found = iter(pid for look in looks for pid in look)
        polls = iter(range(1, 1000))
        last = 2 if len(looks) == 2 else (len(looks) - 2) * admission._LOOK_AGAIN_POLLS + 1
        with (
            tempfile.TemporaryDirectory() as directory,
            contextlib.ExitStack() as held,
            mock.patch.object(admission, "_slot_owner", side_effect=lambda *_: next(found)),
            mock.patch.object(event, "wait", side_effect=lambda _seconds: next(polls) == last and event.set()),
            contextlib.redirect_stderr(stderr),
        ):
            for index in range(slots):
                held.enter_context(admission.file_lock(Path(directory) / f"admission-{index}.lock", timeout=0))
            with admission.admit(Path(directory), slots, 80, 100, event) as entered:
                self.assertIsNone(entered)
        self.assertEqual(list(found), [])
        return [
            line.replace(directory, "DIR").partition(" Fluffle never")[0] for line in stderr.getvalue().splitlines()
        ]

    def test_slots_that_keep_changing_hands_still_explain_the_wait(self) -> None:
        self.assertEqual(
            self.wait_on_full_slots([[1, None], [None, 4]]),
            ["Waiting for parallel review limit (in use by Fluffle process 4) before starting review..."],
        )

    def test_an_unrecognized_holder_is_found_while_other_slots_change(self) -> None:
        lines = self.wait_on_full_slots([[None, 2], [None, 3], [None, 4]])
        self.assertEqual(len(lines), 1)
        self.assertIn("(in use by Fluffle process 3) before starting review... A process that", lines[0])
        self.assertIn(f"holds {Path('DIR') / 'admission-0.lock'}.", lines[0])

    def test_a_holder_that_ends_during_the_wait_is_looked_at_again(self) -> None:
        lines = self.wait_on_full_slots([[7], [7], [None], [None]])
        self.assertEqual(
            lines[0], "Waiting for parallel review limit (in use by Fluffle process 7) before starting review..."
        )
        self.assertEqual(len(lines), 2)
        self.assertIn("does not recognize holds", lines[1])

    def test_each_limiting_resource_is_named_once_and_the_review_resumes(self) -> None:
        samples = [(10.0, 50), (95.0, 500), (10.0, 50), (95.0, 500), (10.0, 500)]
        probes = [{"cpu_percent": cpu, "available_mb": memory} for cpu, memory in samples]
        stderr = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(admission, "host_resources", side_effect=probes),
            mock.patch.object(admission.time, "sleep"),
            contextlib.redirect_stderr(stderr),
            admission.admit(Path(directory), 1, 80, 100) as entered,
        ):
            self.assertIsNotNone(entered)
        self.assertEqual(
            stderr.getvalue().splitlines(),
            [f"Waiting for {name} before starting review..." for name in ("available memory", "host CPU")],
        )


if __name__ == "__main__":
    unittest.main()

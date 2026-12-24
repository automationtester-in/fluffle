"""Isolated tests for supplemental scanner Docker execution."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

from fluffle import docker

HOST = docker.DEFAULT_SCANNER_HOST
COLIMA = "unix:///Users/you/.colima/default/docker.sock"
ACCENTED = "unix:///Users/you/é/docker.sock"


class FakeProcess:
    def __init__(self, output: bytes = b'{"ok":true}\n', *, running_once: bool = False) -> None:
        self.stdout = io.BytesIO(output)
        self.returncode = None if running_once else 0
        self.running_once = running_once
        self.terminated = False
        self.killed = False
        self.poll_count = 0

    def poll(self):
        if self.running_once and self.poll_count == 0:
            self.poll_count += 1
            return None
        if self.running_once and not self.terminated:
            return self.returncode
        return self.returncode if self.returncode is not None else 0

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode or 0


class DockerCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_run_check_uses_pinned_local_hardened_invocation_and_returns_stats(self) -> None:
        process = FakeProcess()
        stats_row = {"CPUPerc": "15.25%", "MemUsage": "4.0MiB / 10MiB"}
        with (
            patch.object(docker.subprocess, "Popen", return_value=process) as popen,
            patch.object(
                docker.subprocess,
                "run",
                return_value=type("R", (), {"returncode": 0, "stdout": json.dumps(stats_row)})(),
            ) as run,
        ):
            code, output, stats = docker.run_check(
                "a" * 64, self.repo, ["scan", "--json"], cpus=1.5, memory_mb=512, timeout=5, cancellation=None
            )
        command = run.call_args_list[0].args[0]
        self.assertIn("create", command)
        self.assertIn("--log-driver=none", command)
        config = Path(command[2])
        self.assertFalse(config.exists())
        for call in [*run.call_args_list, popen.call_args]:
            self.assertEqual(
                call.args[0][:5], ["docker", "--config", str(config), "--host", "unix:///var/run/docker.sock"]
            )
            self.assertEqual(set(call.kwargs["env"]), {"PATH", "LANG"})
        name = command[command.index("--name") + 1]
        self.assertEqual(popen.call_args.args[0][-3:], ["start", "--attach", name])
        self.assertEqual(run.call_args_list[-1].args[0][-3:], ["rm", "-f", name])
        self.assertEqual(code, 0)
        self.assertEqual(output, '{"ok":true}\n')
        self.assertEqual(stats["cpu_percent"], 15.25)
        self.assertEqual(stats["peak_memory_mb"], 4)
        for expected in (
            "unix:///var/run/docker.sock",
            "--pull=never",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=128",
            "--cpus=1.5",
            "--memory=512m",
            "target=/scan,readonly",
            "--workdir=/scan",
        ):
            self.assertTrue(any(expected in arg for arg in command), expected)
        self.assertNotIn("DOCKER_HOST", popen.call_args.kwargs["env"])

    def test_every_scanner_command_uses_the_selected_socket(self) -> None:
        done = docker.subprocess.CompletedProcess([], 0, "")
        with (
            patch.object(docker.subprocess, "Popen", return_value=FakeProcess()) as popen,
            patch.object(docker.subprocess, "run", return_value=done) as run,
        ):
            docker.run_check("a" * 64, self.repo, [], cpus=1, memory_mb=256, timeout=5, cancellation=None, host=COLIMA)
        for call in [*run.call_args_list, popen.call_args]:
            self.assertEqual(call.args[0][3:5], ["--host", COLIMA])

    def test_scanner_host_is_the_local_socket_of_the_selected_docker(self) -> None:
        target = docker.DockerTarget(Path("/private/config"), "pinned")
        fields = ["context", "inspect", "--format", "{{.Endpoints.docker.Host}}"]
        for context, command in (
            (None, ["docker", *fields]),
            ("colima", ["docker", "--context", "colima", *fields, "colima"]),
            (target, ["docker", "--config", str(target.config_dir), "--context", "pinned", *fields, "pinned"]),
        ):
            with (
                self.subTest(context=context),
                patch.dict(docker.os.environ, {"DOCKER_HOST": ""}),
                patch.object(docker, "_run_captured") as run,
            ):
                run.return_value = docker.subprocess.CompletedProcess([], 0, COLIMA + "\n")
                self.assertEqual(docker.scanner_host(context), COLIMA)
                self.assertEqual(run.call_args.args[0], command)
                for code, answer in ((0, "ssh://docker.example"), (0, ""), (0, COLIMA + "\nunix:///x"), (1, COLIMA)):
                    run.return_value = docker.subprocess.CompletedProcess([], code, answer)
                    self.assertEqual(docker.scanner_host(context), HOST)
                for error in (docker.DockerError("no docker"), docker.subprocess.TimeoutExpired("docker", 10)):
                    run.side_effect = error
                    self.assertEqual(docker.scanner_host(context), HOST)

    def test_scanner_host_follows_docker_host_unless_a_context_is_named(self) -> None:
        with (
            patch.dict(docker.os.environ, {"DOCKER_HOST": "unix:///run/user/1000/docker.sock"}),
            patch.object(docker, "_run_captured") as run,
        ):
            self.assertEqual(docker.scanner_host(None), "unix:///run/user/1000/docker.sock")
            run.assert_not_called()
            run.return_value = docker.subprocess.CompletedProcess([], 0, COLIMA)
            self.assertEqual(docker.scanner_host("colima"), COLIMA)
            docker.os.environ["DOCKER_HOST"] = "tcp://docker.example:2376"
            self.assertEqual(docker.scanner_host(None), HOST)

    def test_digest_and_missing_snapshot_validation(self) -> None:
        with self.assertRaises(docker.DockerError):
            docker.run_check("latest", self.repo, [], cpus=1, memory_mb=1, timeout=1, cancellation=None)
        with self.assertRaises(ValueError):
            docker.run_check("sha256:" + "a" * 64, self.repo, [], cpus=0, memory_mb=1, timeout=1, cancellation=None)
        with patch.object(Path, "is_dir", return_value=False), self.assertRaises(docker.DockerError):
            docker.run_check("sha256:" + "a" * 64, self.repo, [], cpus=1, memory_mb=1, timeout=1, cancellation=None)

    def test_missing_docker_is_reported(self) -> None:
        with (
            patch.object(docker.subprocess, "Popen", side_effect=FileNotFoundError),
            patch.object(docker.subprocess, "run", return_value=docker.subprocess.CompletedProcess([], 0, "")),
            self.assertRaises(docker.DockerError),
        ):
            docker.run_check("sha256:" + "a" * 64, self.repo, [], cpus=1, memory_mb=1, timeout=1, cancellation=None)

    def test_run_check_handles_process_that_exits_after_one_poll(self) -> None:
        process = FakeProcess(running_once=True)
        process.returncode = 0
        with (
            patch.object(docker.subprocess, "Popen", return_value=process),
            patch.object(docker.subprocess, "run", return_value=type("R", (), {"returncode": 0, "stdout": ""})()),
            patch.object(docker.time, "sleep"),
        ):
            code, output, _ = docker.run_check(
                "sha256:" + "a" * 64, self.repo, [], cpus=1, memory_mb=1, timeout=1, cancellation=None
            )
        self.assertEqual((code, output), (0, '{"ok":true}\n'))

    def test_short_scan_metrics(self):
        process = FakeProcess(b"[]\nFLUFFLE-STATS 0.025000 2048 0.050000\n")
        with (
            patch.object(docker.subprocess, "Popen", return_value=process),
            patch.object(docker.subprocess, "run", return_value=docker.subprocess.CompletedProcess([], 0, "")) as run,
        ):
            rc, output, stats = docker.run_check(
                "a" * 64, self.repo, ["ruff", "check"], cpus=1, memory_mb=256, timeout=5, cancellation=None
            )
        self.assertIn("-I", run.call_args_list[0].args[0])
        self.assertEqual(
            (rc, output, stats["cpu_seconds"], stats["cpu_percent"], stats["peak_memory_mb"]), (0, "[]", 0.025, 50, 2)
        )

    def test_cancellation_stops_container_and_returns_interrupted(self) -> None:
        process = FakeProcess(running_once=True)
        event = threading.Event()

        def start(*args, **kwargs):
            event.set()
            return process

        with (
            patch.object(docker.subprocess, "Popen", side_effect=start),
            patch.object(docker.subprocess, "run", return_value=type("R", (), {"returncode": 0, "stdout": ""})()),
        ):
            code, _, _ = docker.run_check(
                "sha256:" + "a" * 64, self.repo, [], cpus=1, memory_mb=1, timeout=1, cancellation=event
            )
        self.assertEqual(code, 130)
        self.assertTrue(process.terminated)

    def test_no_start_after_cancel_or_create_error(self):
        event = threading.Event()
        marker = self.repo / "slot.scanner"

        def check():
            return docker.run_check(
                "a" * 64, self.repo, [], cpus=1, memory_mb=256, timeout=5, cancellation=event, marker=marker
            )

        with patch.object(docker.subprocess, "Popen") as start, patch.object(docker.subprocess, "run") as run:
            run.side_effect = OSError()
            with self.assertRaises(docker.DockerError):
                check()
            run.side_effect = None
            run.return_value = docker.subprocess.CompletedProcess([], 1)
            with self.assertRaises(docker.DockerError):
                check()
            self.assertFalse(marker.exists())
            self.assertEqual(run.call_count, 2)
            event.set()
            run.reset_mock()
            self.assertEqual(check()[0], 130)
            run.assert_not_called()
            event.clear()

            def cancel(*args, **kwargs):
                event.set()
                return docker.subprocess.CompletedProcess([], 0, "")

            run.side_effect = cancel
            self.assertEqual(check()[0], 130)
            self.assertFalse(marker.exists())
            start.assert_not_called()

    def test_create_timeout_cleans_up_without_starting_and_retains_unresolved_marker(self):
        marker = self.repo / "slot.scanner"

        def timeout(command, **kwargs):
            self.assertEqual(command[5], "create")
            name, _, socket = marker.read_text().partition("\n")
            self.assertEqual(name, command[command.index("--name") + 1])
            self.assertEqual(unquote(socket), "" if command[4] == HOST else command[4])
            raise docker.subprocess.TimeoutExpired("docker", kwargs["timeout"])

        # Fluffle 0.0.1 reads the whole record as the name, so the standard socket is left out.
        for removed, host, record in (
            (False, HOST, ""),
            (False, COLIMA, f"\n{COLIMA}"),
            (False, ACCENTED, "\nunix:///Users/you/%C3%A9/docker.sock"),
            (True, HOST, None),
        ):
            with (
                self.subTest(removed=removed, host=host),
                patch.object(docker.subprocess, "Popen") as start,
                patch.object(docker.subprocess, "run", side_effect=timeout) as create,
                patch.object(docker, "remove_scanner", return_value=removed) as cleanup,
                self.assertRaises(docker.DockerError if removed else docker.CleanupPendingError) as error,
            ):
                docker.run_check(
                    "a" * 64,
                    self.repo,
                    [],
                    cpus=1,
                    memory_mb=256,
                    timeout=5,
                    cancellation=None,
                    marker=marker,
                    host=host,
                )
            self.assertEqual(isinstance(error.exception, docker.CleanupPendingError), not removed)
            command = create.call_args.args[0]
            name = command[command.index("--name") + 1]
            cleanup.assert_called_once_with(name, host, Path(command[2]))
            start.assert_not_called()
            if removed:
                self.assertFalse(marker.exists())
            else:
                self.assertEqual(marker.read_text(), name + record)
                marker.unlink()

    def test_cleanup_pending_preserves_slot_until_confirmed_absent(self):
        marker = self.repo / "slot.scanner"
        with (
            patch.object(docker.subprocess, "Popen", return_value=FakeProcess()),
            patch.object(docker.subprocess, "run", return_value=docker.subprocess.CompletedProcess([], 0, "")),
            patch.object(docker, "remove_scanner", return_value=False),
            self.assertRaises(docker.CleanupPendingError),
        ):
            docker.run_check(
                "a" * 64, self.repo, [], cpus=1, memory_mb=256, timeout=5, cancellation=None, marker=marker
            )
        name = marker.read_text()
        failed = docker.subprocess.CompletedProcess([], 1)
        with patch.object(docker.subprocess, "run") as run:
            self.assertFalse(docker.remove_scanner("other", HOST))
            self.assertFalse(docker.remove_scanner(name, "tcp://docker.example:2376"))
            run.assert_not_called()
            run.side_effect = [failed, docker.subprocess.CompletedProcess([], 0, "existing")]
            self.assertFalse(docker.remove_scanner(name, HOST))
            run.side_effect = [failed, docker.subprocess.CompletedProcess([], 0, "")]
            self.assertTrue(docker.remove_scanner(name, HOST))
            self.assertEqual(run.call_args.args[0][1], "--config")
            self.assertEqual(run.call_args.args[0][:5], run.call_args_list[-2].args[0][:5])
            self.assertFalse(Path(run.call_args.args[0][2]).exists())
            self.assertEqual(run.call_args.args[0][-1], f"name=^/{name}$")
            run.side_effect = OSError()
            self.assertFalse(docker.remove_scanner(name, HOST))

    def test_timeout_forces_kill_when_wait_does_not_finish(self) -> None:
        process = FakeProcess(running_once=True)

        def wait(*, timeout=None):
            if timeout is not None:
                raise docker.subprocess.TimeoutExpired("docker", timeout)
            process.returncode = -9
            return -9

        process.wait = wait
        with (
            patch.object(docker.subprocess, "Popen", return_value=process),
            patch.object(docker.time, "monotonic", side_effect=[0, 2]),
            patch.object(docker.subprocess, "run", return_value=type("R", (), {"returncode": 0, "stdout": ""})()),
        ):
            code, _, _ = docker.run_check(
                "sha256:" + "a" * 64, self.repo, [], cpus=1, memory_mb=1, timeout=1, cancellation=None
            )
        self.assertEqual(code, 124)
        self.assertTrue(process.killed)

    def test_output_is_capped_and_stats_errors_are_ignored(self) -> None:
        process = FakeProcess(b"x" * (docker._CHECK_OUTPUT_LIMIT + 4))
        invalid = type("R", (), {"returncode": 0, "stdout": "not json"})()
        with (
            patch.object(docker.subprocess, "Popen", return_value=process),
            patch.object(docker.subprocess, "run", return_value=invalid),
        ):
            _, output, stats = docker.run_check(
                "sha256:" + "a" * 64, self.repo, [], cpus=1, memory_mb=1, timeout=1, cancellation=None
            )
        self.assertEqual(len(output), docker._CHECK_OUTPUT_LIMIT)
        self.assertTrue(stats["output_truncated"])

    def test_output_overflow_stops_a_still_running_container(self) -> None:
        process = FakeProcess(b"x" * (docker._CHECK_OUTPUT_LIMIT + 16384), running_once=True)
        with (
            patch.object(docker.subprocess, "Popen", return_value=process),
            patch.object(docker.subprocess, "run", return_value=type("R", (), {"returncode": 0, "stdout": ""})()),
        ):
            code, _, stats = docker.run_check(
                "sha256:" + "a" * 64, self.repo, [], cpus=1, memory_mb=1, timeout=5, cancellation=None
            )
        self.assertEqual(code, 124)
        self.assertTrue(process.terminated)
        self.assertTrue(stats["output_truncated"])

    def test_measure_container_parses_memory_units_and_swallows_failures(self) -> None:
        good = type("R", (), {"returncode": 0, "stdout": json.dumps({"CPUPerc": "1%", "MemUsage": "2GiB / 4GiB"})})()
        with (
            patch.object(docker.subprocess, "run", return_value=good),
            patch.object(docker, "_CHECK_STATS_INTERVAL", 0.01),
        ):
            with docker.measure_container(None, "scan") as measured:
                threading.Event().wait(0.04)
        self.assertEqual(measured["cpu_percent"], 1)
        self.assertEqual(measured["peak_memory_mb"], 2048)

    def test_measure_container_ignores_nonzero_status(self):
        with patch.object(docker.subprocess, "run", return_value=docker.subprocess.CompletedProcess([], 1)) as run:
            with docker.measure_container(None, "scan") as measured:
                threading.Event().wait(0.04)
            run.assert_called()
            self.assertIsNone(measured["cpu_percent"])

    def test_measure_container_tolerates_command_error(self) -> None:
        with patch.object(docker.subprocess, "run", side_effect=OSError("offline")):
            with docker.measure_container("ctx", "scan") as measured:
                pass
        self.assertIsNone(measured["cpu_percent"])

    def test_measure_container_ignores_unknown_memory_units(self) -> None:
        bad = type(
            "R",
            (),
            {"returncode": 0, "stdout": json.dumps({"CPUPerc": "1%", "MemUsage": "unknown / 4MiB"})},
        )()
        with patch.object(docker.subprocess, "run", return_value=bad):
            with docker.measure_container(None, "scan") as measured:
                pass
        self.assertIsNone(measured["peak_memory_mb"])


if __name__ == "__main__":
    unittest.main()

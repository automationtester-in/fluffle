"""Restricted OpenSSH worker transport tests."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fluffle.config import ConfigError
from fluffle.worker_ssh import SSHWorker, _ssh_command, call_worker


class _InputBuffer:
    def __init__(self, error: OSError | None = None) -> None:
        self.data = bytearray()
        self.write_sizes = []
        self.on_write = None
        self.error = error

    def write(self, data: bytes) -> int:
        self.write_sizes.append(len(data))
        if self.error:
            raise self.error
        self.data.extend(data)
        if self.on_write is not None:
            callback, self.on_write = self.on_write, None
            callback()
        return len(data)

    def close(self) -> None:
        pass


class _FakeProcess:
    def __init__(
        self, stdout: bytes, returncode: int = 0, stderr: bytes = b"", input_error: OSError | None = None
    ) -> None:
        self.stdin = _InputBuffer(input_error)
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(stderr)
        self.returncode = returncode

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode

    def kill(self) -> None:
        self.returncode = -9


class WorkerSSHTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.identity = root / "worker_key"
        self.identity.write_text("private-key-placeholder\n", encoding="utf-8")
        self.known_hosts = root / "known_hosts"
        self.known_hosts.write_text("worker.example ssh-ed25519 public-key-placeholder\n", encoding="utf-8")
        self.worker = SSHWorker("worker.example", "fluffle", 2222, self.identity, self.known_hosts, "worker-a")
        self.request = {"op": "status", "worker_id": "worker-a", "run_id": "run-1"}

    def test_command_has_strict_pinning_and_no_remote_command(self) -> None:
        command = _ssh_command(self.worker, 12.5)
        self.assertEqual(command[-2:], ["--", "fluffle@worker.example"])
        self.assertEqual(command[1:3], ["-F", "none"])
        for option in (
            "StrictHostKeyChecking=yes",
            f"UserKnownHostsFile={self.known_hosts}",
            f"GlobalKnownHostsFile={os.devnull}",
            "ProxyCommand=none",
            "ProxyJump=none",
            "ClearAllForwardings=yes",
            "ForwardAgent=no",
            "IdentityAgent=none",
        ):
            self.assertIn(option, command)
        self.assertEqual(command[command.index("-p") + 1], "2222")

    @mock.patch("fluffle.worker_ssh.subprocess.Popen")
    def test_accepts_ipv6_worker_addresses(self, popen: mock.Mock) -> None:
        popen.return_value = _FakeProcess(b'{"worker_id":"worker-a"}')
        worker = SSHWorker("2001:db8::1", "fluffle", 22, self.identity, self.known_hosts, "worker-a")
        call_worker(worker, self.request)
        self.assertEqual(popen.call_args.args[0][-1], "fluffle@2001:db8::1")

    @mock.patch("fluffle.worker_ssh.subprocess.Popen")
    def test_sends_single_json_request_and_accepts_matching_worker(self, popen: mock.Mock) -> None:
        process = _FakeProcess(b'{"worker_id":"worker-a","ok":true}\n')
        popen.return_value = process
        result = call_worker(self.worker, self.request)
        self.assertEqual(result, {"worker_id": "worker-a", "ok": True})
        self.assertEqual(process.stdin.data, b'{"op":"status","run_id":"run-1","worker_id":"worker-a"}\n')
        kwargs = popen.call_args.kwargs
        self.assertEqual(kwargs["env"]["LC_ALL"], "C")
        self.assertNotIn("HOME", kwargs["env"])
        self.assertEqual(popen.call_args.args[0][-2:], ["--", "fluffle@worker.example"])

    @mock.patch("fluffle.worker_ssh.subprocess.Popen")
    def test_streams_large_json_request_in_bounded_writes(self, popen: mock.Mock) -> None:
        process = _FakeProcess(b'{"worker_id":"worker-a"}')
        popen.return_value = process
        request = {"worker_id": "worker-a", "payload": "x" * (128 * 1024)}
        call_worker(self.worker, request)
        self.assertEqual(
            bytes(process.stdin.data), (json.dumps(request, sort_keys=True, separators=(",", ":")) + "\n").encode()
        )
        self.assertLessEqual(max(process.stdin.write_sizes), 64 * 1024)

    @mock.patch("fluffle.worker_ssh.subprocess.Popen")
    def test_request_is_frozen_before_transport_writes(self, popen: mock.Mock) -> None:
        process = _FakeProcess(b'{"worker_id":"worker-a"}')
        popen.return_value = process
        request = dict(self.request, worker_id="worker-a")
        expected = (json.dumps(request, sort_keys=True, separators=(",", ":")) + "\n").encode()
        process.stdin.on_write = lambda: request.update(run_id="run-mutated")
        call_worker(self.worker, request)
        self.assertEqual(bytes(process.stdin.data), expected)

    def test_rejects_invalid_connection_details(self) -> None:
        with self.assertRaisesRegex(ConfigError, "Configure an SSHWorker"):
            call_worker(None, self.request)  # type: ignore[arg-type]
        cases = (
            (
                SSHWorker("-oProxyCommand=bad", "fluffle", 22, self.identity, self.known_hosts, "worker-a"),
                self.request,
                1,
            ),
            (SSHWorker("bad:host", "fluffle", 22, self.identity, self.known_hosts, "worker-a"), self.request, 1),
            (SSHWorker("worker.example", "bad user", 22, self.identity, self.known_hosts, "worker-a"), self.request, 1),
            (SSHWorker("worker.example", "fluffle", 0, self.identity, self.known_hosts, "worker-a"), self.request, 1),
            (SSHWorker("worker.example", "fluffle", 22, self.identity, self.known_hosts, "bad/id"), self.request, 1),
            (self.worker, {"worker_id": "wrong"}, 1),
            (self.worker, self.request, 0),
            (self.worker, self.request, True),
            (self.worker, self.request, float("nan")),
            (self.worker, self.request, float("inf")),
        )
        for worker, request, timeout in cases:
            with self.subTest(worker=worker, timeout=timeout), self.assertRaises(ConfigError):
                call_worker(worker, request, timeout=timeout)

    def test_translates_pin_file_stat_errors(self) -> None:
        with mock.patch.object(Path, "is_file", side_effect=OSError("inaccessible")):
            with self.assertRaisesRegex(ConfigError, "SSH identity file is missing or empty"):
                call_worker(self.worker, self.request)

    def test_rejects_unsafe_openssh_paths(self) -> None:
        spaced = Path(self.temp.name) / "key with space"
        spaced.write_text("placeholder", encoding="utf-8")
        percent = Path(self.temp.name) / "known%h"
        percent.write_text("placeholder", encoding="utf-8")
        cases = (
            SSHWorker("worker.example", "fluffle", 22, spaced, self.known_hosts, "worker-a"),
            SSHWorker("worker.example", "fluffle", 22, self.identity, percent, "worker-a"),
            SSHWorker("worker.example", "fluffle", 22, self.identity, percent.with_name("team's-pins"), "worker-a"),
            SSHWorker("worker.example", "fluffle", 22, self.identity, percent.with_name('team"pins'), "worker-a"),
            SSHWorker("worker.example", "fluffle", 22, self.identity, percent.with_name("${USER}-pins"), "worker-a"),
            SSHWorker("worker.example", "fluffle", 22, str(self.identity), self.known_hosts, "worker-a"),
        )
        for worker in cases:
            with self.subTest(worker=worker), self.assertRaisesRegex(ConfigError, "absolute path"):
                call_worker(worker, self.request)

    def test_rejects_missing_or_empty_pin_material(self) -> None:
        for identity, known_hosts in (
            (self.identity.with_name("missing"), self.known_hosts),
            (self.identity, self.known_hosts.with_name("missing")),
        ):
            with self.subTest(identity=identity, known_hosts=known_hosts), self.assertRaises(ConfigError):
                call_worker(SSHWorker("worker.example", "fluffle", 22, identity, known_hosts, "worker-a"), self.request)
        empty = Path(self.temp.name) / "empty"
        empty.touch()
        with self.assertRaises(ConfigError):
            call_worker(SSHWorker("worker.example", "fluffle", 22, self.identity, empty, "worker-a"), self.request)

    @mock.patch("fluffle.worker_ssh.subprocess.Popen")
    def test_rejects_nonzero_ssh_exit(self, popen: mock.Mock) -> None:
        popen.return_value = _FakeProcess(b"", returncode=255)
        with self.assertRaisesRegex(ConfigError, "connection failed"):
            call_worker(self.worker, self.request)

    @mock.patch("fluffle.worker_ssh.subprocess.Popen")
    def test_drains_stderr_and_handles_closed_remote_stdin(self, popen: mock.Mock) -> None:
        popen.return_value = _FakeProcess(
            b'{"worker_id":"worker-a"}', stderr=b"remote diagnostic", input_error=BrokenPipeError()
        )
        read = mock.Mock(wraps=popen.return_value.stderr.read)
        popen.return_value.stderr.read = read
        self.assertEqual(call_worker(self.worker, self.request), {"worker_id": "worker-a"})
        self.assertEqual(read.call_args_list, [mock.call(65536), mock.call(65536)])

    @mock.patch("fluffle.worker_ssh.subprocess.Popen")
    def test_translates_timeout_and_startup_failure(self, popen: mock.Mock) -> None:
        process = _FakeProcess(b"", returncode=None)
        process.wait = mock.Mock(side_effect=[subprocess.TimeoutExpired("ssh", 1), None])
        popen.return_value = process
        with self.assertRaisesRegex(ConfigError, "deadline"):
            call_worker(self.worker, self.request)
        popen.side_effect = OSError("not installed")
        with self.assertRaisesRegex(ConfigError, "Could not start OpenSSH"):
            call_worker(self.worker, self.request)

    @mock.patch("fluffle.worker_ssh.subprocess.Popen")
    def test_interrupt_closes_ssh_and_its_pipes(self, popen: mock.Mock) -> None:
        process = _FakeProcess(b"", returncode=None)
        process.wait = mock.Mock(side_effect=[KeyboardInterrupt, -9])
        popen.return_value = process
        with self.assertRaises(KeyboardInterrupt):
            call_worker(self.worker, self.request)
        self.assertEqual(process.returncode, -9)
        self.assertEqual(process.wait.call_count, 2)
        self.assertTrue(process.stdout.closed)
        self.assertTrue(process.stderr.closed)

    @mock.patch("fluffle.worker_ssh.subprocess.Popen")
    def test_thread_start_failure_closes_ssh(self, popen: mock.Mock) -> None:
        process = _FakeProcess(b"", returncode=None)
        popen.return_value = process
        with mock.patch("threading.Thread.start", side_effect=RuntimeError("could not start thread")):
            with self.assertRaisesRegex(RuntimeError, "could not start thread"):
                call_worker(self.worker, self.request)
        self.assertEqual(process.returncode, -9)
        self.assertTrue(process.stdout.closed)
        self.assertTrue(process.stderr.closed)

    @mock.patch("fluffle.worker_ssh.subprocess.Popen")
    def test_rejects_oversized_invalid_and_mismatched_responses(self, popen: mock.Mock) -> None:
        with mock.patch("fluffle.worker_ssh._MAX_RESPONSE_BYTES", 10):
            popen.return_value = _FakeProcess(b" " * 11)
            with self.assertRaisesRegex(ConfigError, "exceeded"):
                call_worker(self.worker, self.request)
        for response, error in (
            (b"not json", "invalid JSON"),
            (b"[]", "must be a JSON object"),
            (b'{"worker_id":"other"}', "different worker ID"),
        ):
            popen.return_value = _FakeProcess(response)
            with self.subTest(response=response), self.assertRaisesRegex(ConfigError, error):
                call_worker(self.worker, self.request)

    def test_rejects_unserializable_and_oversized_requests(self) -> None:
        with self.assertRaisesRegex(ConfigError, "not valid JSON"):
            call_worker(self.worker, {"worker_id": "worker-a", "bad": object()})
        with mock.patch("fluffle.worker_ssh._MAX_REQUEST_BYTES", 10):
            with self.assertRaisesRegex(ConfigError, "too large"):
                call_worker(self.worker, {"worker_id": "worker-a", "payload": "x" * 20})


if __name__ == "__main__":
    unittest.main()

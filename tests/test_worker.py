"""Tests for the worker's bounded admission and durable request state."""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fluffle import docker, worker
from fluffle import state as state_module
from fluffle.config import ConfigError
from fluffle.request_store import RequestStore
from fluffle.state import State, process_started
from fluffle.worker import WorkerProfile, WorkerService, input_digest


class WorkerServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "state"
        credential_home = self.root / "secrets" / "alice-example" / "home"
        credential_home.mkdir(parents=True)
        self.pack = b"frozen git pack"
        self.service = WorkerService(self.root, "worker-a", {"alice-example": WorkerProfile(2, credential_home)})
        self.metadata = {
            "id": "req-001",
            "repository": "example/project",
            "provider_origin": "https://github.com/example/project",
            "base": "a" * 40,
            "head": "b" * 40,
            "local": False,
            "include_untracked": False,
            "patch_sha256": None,
            "created_at_utc": "2026-01-01T00:00:00Z",
            "branch": "main",
            "shallow": "",
            "object_format": "sha1",
            "pack_sha256": hashlib.sha256(self.pack).hexdigest(),
        }

    def request(self, **updates: object) -> dict:
        payload: dict = {
            "op": "submit",
            "worker_id": "worker-a",
            "run_id": "run-001",
            "request_id": "req-001",
            "profile": "alice-example",
            "input": {"metadata": self.metadata, "pack_b64": base64.b64encode(self.pack).decode("ascii")},
        }
        payload.update(updates)
        if "digest" not in updates:
            payload["digest"] = input_digest("alice-example", self.metadata, self.pack)
        return payload

    def test_submit_is_private_and_idempotent(self) -> None:
        first = self.service.handle(self.request())
        second = self.service.handle(self.request())
        self.assertEqual(first, second)
        self.assertEqual(first["status"], "queued")
        saved_pack = self.root / "worker" / "inputs" / "run-001" / "objects.pack"
        self.assertEqual(saved_pack.read_bytes(), self.pack)
        if os.name != "nt":
            self.assertEqual(saved_pack.stat().st_mode & 0o777, 0o600)

    def test_submit_retries_if_the_frozen_input_cannot_be_synced(self) -> None:
        sync = worker._sync_directory

        def fail_sync(path: Path) -> None:
            if path == self.service.inputs:
                raise OSError("Could not sync saved input.")
            sync(path)

        with patch.object(worker, "_sync_directory", side_effect=fail_sync):
            with self.assertRaisesRegex(OSError, "sync saved input"):
                self.service.handle(self.request())
        self.assertFalse((self.service.jobs / "run-001.json").exists())
        self.assertEqual(self.service.handle(self.request())["status"], "queued")

    def test_submit_accepts_root_and_git_branch_punctuation(self) -> None:
        self.metadata.update(repository=".", branch="feature/api+docs", provider_origin="")
        self.assertEqual(self.service.handle(self.request())["status"], "queued")
        self.metadata["branch"] = ""
        self.assertEqual(self.service.handle(self.request(run_id="run-002"))["status"], "queued")

    def test_job_access_respects_current_profile_allowlist(self) -> None:
        self.service.handle(self.request())
        home = self.root / "secrets" / "bob-example" / "home"
        home.mkdir(parents=True)
        restricted = WorkerService(self.root, "worker-a", {"bob-example": WorkerProfile(2, home)})
        for op in ("status", "stop", "fetch"):
            with self.subTest(op=op), self.assertRaisesRegex(ConfigError, "run ID was not found"):
                restricted.handle({"op": op, "worker_id": "worker-a", "run_id": "run-001"})
        status = self.service.handle({"op": "status", "worker_id": "worker-a", "run_id": "run-001"})
        self.assertEqual(status["status"], "queued")

    def test_fetch_waits_for_terminal_cleanup(self) -> None:
        self.service.handle(self.request())
        state = State(self.root)
        with patch("fluffle.grouped.GroupedReviews") as executor_type:

            def execute(request_id: str, runs: list[dict]) -> int:
                RequestStore(state).update_run(
                    request_id,
                    runs[0]["id"],
                    status="stopped",
                    reason="pending Docker cleanup",
                    execution_claim="claim",
                    docker_cleanup_confirmed=False,
                )
                return 130

            executor_type.return_value.execute.side_effect = execute
            self.assertEqual(self.service.run_job("run-001", SimpleNamespace(), state, None, Path(self.temp.name)), 130)
        status = self.service.handle({"op": "status", "worker_id": "worker-a", "run_id": "run-001"})
        self.assertEqual(status["status"], "recovering")
        with self.assertRaisesRegex(ConfigError, "no confirmed terminal result"):
            self.service.handle({"op": "fetch", "worker_id": "worker-a", "run_id": "run-001"})
        attempt_id = self.service._load_job("run-001")["attempt_id"]
        RequestStore(state).update_run("req-001", attempt_id, docker_cleanup_confirmed=True)
        with patch("fluffle.worker.pid_alive", return_value=False):
            status = self.service.status_job("run-001", SimpleNamespace(), state, None, Path(self.temp.name))
        self.assertEqual(status["status"], "stopped")

    def test_submit_replaces_unpublished_staging_input(self) -> None:
        stale = self.root / "worker" / "inputs" / "run-001"
        stale.mkdir()
        (stale / "objects.pack").write_bytes(b"partial")
        self.service.handle(self.request())
        self.assertEqual((stale / "objects.pack").read_bytes(), self.pack)

    def test_run_id_cannot_be_reused_for_different_input(self) -> None:
        self.service.handle(self.request())
        changed = b"different pack"
        duplicate = self.request()
        duplicate["input"]["pack_b64"] = base64.b64encode(changed).decode("ascii")
        duplicate["input"]["metadata"]["pack_sha256"] = hashlib.sha256(changed).hexdigest()
        duplicate["digest"] = input_digest("alice-example", duplicate["input"]["metadata"], changed)
        with self.assertRaisesRegex(ConfigError, "already admitted"):
            self.service.handle(duplicate)

    def test_worker_id_is_checked_before_operation(self) -> None:
        with self.assertRaisesRegex(ConfigError, "does not match"):
            self.service.handle({"op": "submit", "worker_id": "other"})
        with self.assertRaisesRegex(ConfigError, "Worker ID"):
            WorkerService(self.root, "../worker", {"alice-example": self.service.profiles["alice-example"]})

    def test_envelope_and_operation_schemas_are_bounded(self) -> None:
        with self.assertRaisesRegex(ConfigError, "JSON object"):
            self.service.handle([])
        with self.assertRaisesRegex(ConfigError, "valid JSON data"):
            self.service.handle({"op": "status", "worker_id": "worker-a", "x": object()})
        with patch("fluffle.worker._MAX_ENVELOPE", 2):
            with self.assertRaisesRegex(ConfigError, "maximum size"):
                self.service.handle({"op": "status", "worker_id": "worker-a"})

    def test_digest_profile_and_metadata_are_verified(self) -> None:
        wrong_digest = self.request(digest="0" * 64)
        with self.assertRaisesRegex(ConfigError, "digest verification"):
            self.service.handle(wrong_digest)
        wrong_profile = self.request(profile="other")
        with self.assertRaisesRegex(ConfigError, "not configured"):
            self.service.handle(wrong_profile)
        malformed = self.request()
        malformed["input"]["metadata"]["unsafe"] = "path"
        with self.assertRaisesRegex(ConfigError, "metadata has an invalid schema"):
            self.service.handle(malformed)

    def test_patch_is_verified_and_must_match_local_flag(self) -> None:
        patch = b"diff"
        metadata = dict(self.metadata, local=True, patch_sha256=hashlib.sha256(patch).hexdigest())
        request = self.request()
        request["input"] = {
            "metadata": metadata,
            "pack_b64": base64.b64encode(self.pack).decode("ascii"),
            "patch_b64": base64.b64encode(patch).decode("ascii"),
        }
        request["digest"] = input_digest("alice-example", metadata, self.pack, patch)
        self.assertEqual(self.service.handle(request)["status"], "queued")
        bad = self.request()
        bad["input"]["patch_b64"] = base64.b64encode(patch).decode("ascii")
        with self.assertRaisesRegex(ConfigError, "cannot contain a patch"):
            self.service.handle(bad)

        empty_metadata = dict(self.metadata, local=True, patch_sha256=hashlib.sha256(b"").hexdigest())
        empty = self.request(run_id="run-empty-patch")
        empty["input"] = {"metadata": empty_metadata, "pack_b64": base64.b64encode(self.pack).decode("ascii")}
        empty["digest"] = input_digest("alice-example", empty_metadata, self.pack)
        self.service.handle(empty)
        self.assertEqual((self.root / "worker" / "inputs" / "run-empty-patch" / "changes.patch").read_bytes(), b"")

    def test_status_stop_and_fetch_are_explicit(self) -> None:
        self.service.handle(self.request())
        status = self.service.handle({"op": "status", "worker_id": "worker-a", "run_id": "run-001"})
        self.assertEqual(status["status"], "queued")
        stopped = self.service.handle({"op": "stop", "worker_id": "worker-a", "run_id": "run-001"})
        self.assertEqual(stopped["status"], "stopped")
        self.assertTrue(stopped["stop_requested"])
        fetch = self.service.handle({"op": "fetch", "worker_id": "worker-a", "run_id": "run-001"})
        self.assertEqual(fetch["artifacts"], {})

    def test_worker_and_operation_validation(self) -> None:
        with self.assertRaisesRegex(ConfigError, "operation must be"):
            self.service.handle({"op": "unknown", "worker_id": "worker-a"})
        with self.assertRaisesRegex(ConfigError, "operation must be"):
            self.service.handle({"op": [], "worker_id": "worker-a"})
        with self.assertRaisesRegex(ConfigError, "run IDs"):
            self.service.handle({"op": "status", "worker_id": "worker-a", "run_id": "../bad"})
        with self.assertRaisesRegex(ConfigError, "not found"):
            self.service.handle({"op": "status", "worker_id": "worker-a", "run_id": "missing"})
        corrupt = self.root / "corrupt.json"
        corrupt.write_text("not json", encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "unreadable"):
            self.service._read(corrupt)
        corrupt.write_text("[]", encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "invalid"):
            self.service._read(corrupt)
        with self.assertRaisesRegex(ConfigError, "maximum size"):
            self.service.handle({"op": "unknown", "worker_id": "worker-a", "extra": "x" * (128 * 1024 * 1024)})

    def test_constructor_requires_real_policy_and_credentials(self) -> None:
        with self.assertRaisesRegex(ConfigError, "at least one"):
            WorkerService(self.root, "worker-a", {})
        with self.assertRaisesRegex(ConfigError, "credentials.*missing"):
            WorkerService(
                self.root / "other",
                "worker-a",
                {"alice-example": WorkerProfile(1, self.root / "other" / "secrets" / "alice-example" / "home")},
            )
        credential_home = self.root / "secrets" / "alice-example" / "home"
        with self.assertRaisesRegex(ConfigError, "positive hourly"):
            WorkerService(self.root, "worker-a", {"alice-example": WorkerProfile(0, credential_home)})
        with self.assertRaisesRegex(ConfigError, "private Fluffle credential home"):
            WorkerService(self.root, "worker-a", {"alice-example": WorkerProfile(1, self.root / "elsewhere")})

    def test_constructor_rejects_a_symlinked_credential_home(self) -> None:
        home = self.root / "secrets" / "alice-example" / "home"
        home.rmdir()
        external = Path(self.temp.name) / "outside"
        external.mkdir()
        try:
            home.symlink_to(external, target_is_directory=True)
        except OSError as exc:
            if os.name != "nt":
                raise
            self.skipTest(f"Windows cannot create the test symlink: {exc}")
        with self.assertRaisesRegex(ConfigError, "symbolic links"):
            WorkerService(self.root, "worker-a", {"alice-example": WorkerProfile(1, home)})

    def test_constructor_accepts_the_configured_state_root_alias(self) -> None:
        alias = self.root.with_name("state-alias")
        try:
            alias.symlink_to(self.root, target_is_directory=True)
        except OSError as exc:
            if os.name != "nt":
                raise
            self.skipTest(f"Windows cannot create the test symlink: {exc}")
        for root in (alias, self.root):
            home = State(root).auth_home("alice-example")
            service = WorkerService(alias, "worker-a", {"alice-example": WorkerProfile(1, home)})
            self.assertEqual(service.root, self.root)

    def test_run_job_reconstructs_request_and_records_terminal_result(self) -> None:
        self.service.handle(self.request())
        state = State(self.root)
        with patch("fluffle.grouped.GroupedReviews") as executor_type:
            executor = executor_type.return_value

            def execute(request_id: str, runs: list[dict]) -> int:
                store = RequestStore(state)
                store.update_run(request_id, runs[0]["id"], status="complete", reason=None)
                return 0

            executor.execute.side_effect = execute
            result = self.service.run_job("run-001", SimpleNamespace(), state, None, Path(self.temp.name))
        self.assertEqual(result, 0)
        self.assertEqual(
            self.service.handle({"op": "status", "worker_id": "worker-a", "run_id": "run-001"})["status"], "complete"
        )
        request_dir = self.root / "data" / ".fluffle-requests" / "records" / "req-001"
        self.assertEqual((request_dir / "objects.pack").read_bytes(), self.pack)
        self.assertFalse((self.service.inputs / "run-001").exists())
        self.assertEqual(self.service.handle(self.request())["status"], "complete")

    def test_claimed_job_records_runtime_failure_and_status_keeps_its_reason(self) -> None:
        self.service.handle(self.request())
        state = State(self.root)
        image = "sha256:" + "a" * 64
        reason = "The approved worker image ID is unavailable."
        with (
            patch.object(docker, "verify_worker_runtime", side_effect=docker.DockerError(reason)) as verify,
            patch("fluffle.grouped.GroupedReviews") as grouped,
        ):
            with self.assertRaisesRegex(docker.DockerError, reason):
                self.service.run_job("run-001", SimpleNamespace(), state, "rootless", self.root, image=image)
            self.assertEqual(
                self.service.run_job("run-001", SimpleNamespace(), state, "rootless", self.root, image=image), 1
            )
        verify.assert_called_once_with("rootless", image)
        grouped.assert_not_called()
        with patch("fluffle.worker.pid_alive", return_value=False):
            response = self.service.status_job("run-001", SimpleNamespace(), state, "rootless", self.root, image=image)
        self.assertEqual(response["status"], "failure")
        self.assertEqual(self.service._load_job("run-001")["reason"], reason)

    def test_run_job_does_not_repeat_after_an_execution_exception(self) -> None:
        self.service.handle(self.request())
        with patch("fluffle.grouped.GroupedReviews") as executor_type:
            executor_type.return_value.execute.side_effect = RuntimeError("review failed")
            with self.assertRaisesRegex(RuntimeError, "review failed"):
                self.service.run_job("run-001", SimpleNamespace(), State(self.root), None, Path(self.temp.name))
        status = self.service.handle({"op": "status", "worker_id": "worker-a", "run_id": "run-001"})
        self.assertEqual(status["status"], "unknown")
        with self.assertRaisesRegex(ConfigError, "no confirmed terminal result"):
            self.service.handle({"op": "fetch", "worker_id": "worker-a", "run_id": "run-001"})
        self.assertEqual(
            self.service.run_job("run-001", SimpleNamespace(), State(self.root), None, Path(self.temp.name)), 1
        )

    def test_failed_result_publication_waits_for_reconciliation_before_fetch(self) -> None:
        self.service.handle(self.request())
        state = State(self.root)
        write = self.service._write

        def execute(request_id: str, runs: list[dict]) -> int:
            RequestStore(state).update_run(request_id, runs[0]["id"], status="complete", reason=None)
            return 0

        def write_job(path: Path, value: dict) -> None:
            if value.get("status") == "complete":
                raise OSError("could not write completed job")
            write(path, value)

        with (
            patch("fluffle.grouped.GroupedReviews") as executor,
            patch.object(self.service, "_write", side_effect=write_job),
            self.assertRaisesRegex(OSError, "could not write completed job"),
        ):
            executor.return_value.execute.side_effect = execute
            self.service.run_job("run-001", SimpleNamespace(), state, None, Path(self.temp.name))
        fetch = {"op": "fetch", "worker_id": "worker-a", "run_id": "run-001"}
        with self.assertRaisesRegex(ConfigError, "no confirmed terminal result"):
            self.service.handle(fetch)
        with patch("fluffle.worker.pid_alive", return_value=False):
            result = self.service.status_job("run-001", SimpleNamespace(), state, None, Path(self.temp.name))
        self.assertEqual(result["status"], "complete")
        self.assertEqual(self.service.handle(fetch)["run"]["status"], "complete")

    def test_stopped_or_claimed_jobs_are_not_restarted(self) -> None:
        self.service.handle(self.request())
        job_path = self.root / "worker" / "jobs" / "run-001.json"
        row = json.loads(job_path.read_text(encoding="utf-8"))
        row["status"] = "running"
        row["worker_pid"] = 99999999
        row["worker_started"] = "gone"
        job_path.write_text(json.dumps(row), encoding="utf-8")
        self.assertEqual(
            self.service.handle({"op": "status", "worker_id": "worker-a", "run_id": "run-001"})["status"], "unknown"
        )

        other = self.request(run_id="run-002")
        self.service.handle(other)
        with patch.object(State, "request_cancel", side_effect=OSError("unavailable")) as cancel:
            stopped = self.service.handle({"op": "stop", "worker_id": "worker-a", "run_id": "run-002"})
        self.assertEqual(stopped["status"], "stopped")
        self.assertFalse((self.service.inputs / "run-002").exists())
        cancel.assert_not_called()
        self.assertEqual(
            self.service.run_job("run-002", SimpleNamespace(), State(self.root), None, Path(self.temp.name)), 1
        )

    def test_running_stop_and_fetch_return_only_expected_artifacts(self) -> None:
        self.service.handle(self.request())
        job_path = self.root / "worker" / "jobs" / "run-001.json"
        row = json.loads(job_path.read_text(encoding="utf-8"))
        row["status"] = "running"
        row["worker_pid"] = os.getpid()
        row["worker_started"] = process_started(row["worker_pid"])
        job_path.write_text(json.dumps(row), encoding="utf-8")
        self.assertEqual(
            self.service.handle({"op": "status", "worker_id": "worker-a", "run_id": "run-001"})["status"],
            "running",
        )
        self.assertEqual(
            self.service.handle({"op": "stop", "worker_id": "worker-a", "run_id": "run-001"})["status"],
            "stopping",
        )
        with self.assertRaisesRegex(ConfigError, "no confirmed terminal result"):
            self.service.handle({"op": "fetch", "worker_id": "worker-a", "run_id": "run-001"})
        row["status"] = "complete"
        job_path.write_text(json.dumps(row), encoding="utf-8")
        fetch = {"op": "fetch", "worker_id": "worker-a", "run_id": "run-001"}
        attempt_id = row["attempt_id"]
        profile_reports = self.root / "data" / "alice-example"
        profile_reports.mkdir(parents=True)
        (profile_reports / "run-001.txt").write_text("unrelated report", encoding="utf-8")
        (profile_reports / f"{attempt_id}.txt").write_text("report", encoding="utf-8")
        log_dir = self.root / "logs"
        log_dir.mkdir()
        (log_dir / f"{attempt_id}.log").write_text("log", encoding="utf-8")
        evidence_dir = self.root / "data" / "evidence"
        evidence_dir.mkdir()
        (evidence_dir / f"{attempt_id}.json").write_text("{}", encoding="utf-8")
        self.assertEqual(self.service.handle(fetch)["artifacts"], {})
        store = RequestStore(State(self.root))
        store._write(store.records / "req-001" / "runs.json", [self.service._run_record(row)])
        fetched = self.service.handle(fetch)
        self.assertEqual(set(fetched["artifacts"]), {"report.txt", "run.log", "evidence.json"})
        self.assertEqual(base64.b64decode(fetched["artifacts"]["report.txt"]), b"report")
        # The review's container can write its report folder. A link there must not hand out another file.
        report = profile_reports / f"{attempt_id}.txt"
        opener = state_module._open_without_links

        def replaced(path: str, flags: int) -> int:
            if Path(path) == report:
                raise OSError(errno.ELOOP, "link")
            return opener(path, flags)

        with patch.object(state_module, "_open_without_links", side_effect=replaced):
            self.assertEqual(set(self.service.handle(fetch)["artifacts"]), {"run.log", "evidence.json"})
        with patch.object(state_module, "_open_without_links", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.service.handle(fetch)
        for opened in (SimpleNamespace(st_mode=stat.S_IFIFO), (profile_reports / "run-001.txt").stat()):
            with patch.object(worker.os, "fstat", return_value=opened):
                self.assertEqual(self.service.handle(fetch)["artifacts"], {})
        report.unlink()
        self.assertNotIn("report.txt", self.service.handle(fetch)["artifacts"])
        report.write_text("report", encoding="utf-8")
        if os.name != "nt":  # the worker runs on Linux only, and links on Windows need extra rights
            report.unlink()
            report.symlink_to(profile_reports / "run-001.txt")
            self.assertEqual(set(self.service.handle(fetch)["artifacts"]), {"run.log", "evidence.json"})
            with self.assertRaises(OSError):  # also when the link appears after the check
                state_module._open_without_links(str(report), os.O_RDONLY)
            report.unlink()
            report.write_text("report", encoding="utf-8")
        with patch("fluffle.worker._MAX_FETCH_BYTES", 5):
            with self.assertRaisesRegex(ConfigError, "safe transfer limit"):
                self.service.handle({"op": "fetch", "worker_id": "worker-a", "run_id": "run-001"})
        self.assertEqual(
            self.service.handle({"op": "stop", "worker_id": "worker-a", "run_id": "run-001"})["status"],
            "complete",
        )

    def test_run_job_rejects_state_and_record_conflicts(self) -> None:
        self.service.handle(self.request())
        with self.assertRaisesRegex(ConfigError, "state root does not match"):
            self.service.run_job("run-001", SimpleNamespace(), State(self.root / "other"), None, Path(self.temp.name))
        request_dir = self.root / "data" / ".fluffle-requests" / "records" / "req-001"
        request_dir.mkdir(parents=True)
        (request_dir / "request.json").write_text(json.dumps(dict(self.metadata, head="different")), encoding="utf-8")
        self.service.handle(self.request(run_id="run-002"))
        job_path = self.root / "worker" / "jobs" / "run-002.json"
        row = json.loads(job_path.read_text(encoding="utf-8"))
        del row["attempt_id"]
        job_path.write_text(json.dumps(row), encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "conflicts with existing"):
            self.service.run_job("run-002", SimpleNamespace(), State(self.root), None, Path(self.temp.name))

    def test_running_job_is_already_claimed(self) -> None:
        self.service.handle(self.request())
        job_path = self.root / "worker" / "jobs" / "run-001.json"
        row = json.loads(job_path.read_text(encoding="utf-8"))
        row["status"] = "running"
        job_path.write_text(json.dumps(row), encoding="utf-8")
        self.assertEqual(
            self.service.run_job("run-001", SimpleNamespace(), State(self.root), None, Path(self.temp.name)), 1
        )

    def test_run_job_rechecks_frozen_input_before_reconstruction(self) -> None:
        self.service.handle(self.request())
        pack = self.root / "worker" / "inputs" / "run-001" / "objects.pack"
        pack.write_bytes(b"tampered")
        with self.assertRaisesRegex(ConfigError, "failed checksum verification"):
            self.service.run_job("run-001", SimpleNamespace(), State(self.root), None, Path(self.temp.name))

        self.service.handle(self.request(run_id="run-002"))
        (self.root / "worker" / "inputs" / "run-002" / "objects.pack").unlink()
        with self.assertRaisesRegex(ConfigError, "cannot be read"):
            self.service.run_job("run-002", SimpleNamespace(), State(self.root), None, Path(self.temp.name))

    def test_run_job_replays_saved_local_patch_and_stop_marker(self) -> None:
        patch_bytes = b"diff --git a/file b/file\n"
        metadata = dict(self.metadata, local=True, patch_sha256=hashlib.sha256(patch_bytes).hexdigest())
        request = self.request()
        request["input"] = {
            "metadata": metadata,
            "pack_b64": base64.b64encode(self.pack).decode("ascii"),
            "patch_b64": base64.b64encode(patch_bytes).decode("ascii"),
        }
        request["digest"] = input_digest("alice-example", metadata, self.pack, patch_bytes)
        self.service.handle(request)
        job_path = self.root / "worker" / "jobs" / "run-001.json"
        row = json.loads(job_path.read_text(encoding="utf-8"))
        row["stop_requested"] = True
        job_path.write_text(json.dumps(row), encoding="utf-8")
        state = State(self.root)
        with patch("fluffle.grouped.GroupedReviews") as executor_type:

            def execute(request_id: str, runs: list[dict]) -> int:
                RequestStore(state).update_run(request_id, runs[0]["id"], status="stopped", reason="stopped")
                return 130

            executor_type.return_value.execute.side_effect = execute
            self.assertEqual(self.service.run_job("run-001", SimpleNamespace(), state, None, Path(self.temp.name)), 130)
        request_dir = self.root / "data" / ".fluffle-requests" / "records" / "req-001"
        self.assertEqual((request_dir / "changes.patch").read_bytes(), patch_bytes)
        self.assertTrue(state.cancel_requested(self.service._load_job("run-001")["attempt_id"]))
        self.assertFalse(state.cancel_requested("run-001"))

    def test_run_job_requires_the_saved_attempt(self) -> None:
        self.service.handle(self.request())
        state = State(self.root)
        request_dir = self.root / "data" / ".fluffle-requests" / "records" / "req-001"
        request_dir.mkdir(parents=True)
        (request_dir / "request.json").write_text(json.dumps(self.metadata), encoding="utf-8")
        RequestStore(state)._write(request_dir / "runs.json", [])
        with patch.object(RequestStore, "runs", return_value=[]):
            with self.assertRaisesRegex(ConfigError, "missing from its saved request"):
                self.service.run_job("run-001", SimpleNamespace(), state, None, Path(self.temp.name))

    def test_run_job_adds_attempt_to_existing_request(self) -> None:
        credential_home = self.root / "secrets" / "bob-example" / "home"
        credential_home.mkdir(parents=True)
        self.service = WorkerService(
            self.root,
            "worker-a",
            {
                "alice-example": self.service.profiles["alice-example"],
                "bob-example": WorkerProfile(2, credential_home),
            },
        )
        state = State(self.root)
        store = RequestStore(state)
        request_dir = store.records / "req-001"
        request_dir.mkdir(parents=True)
        (request_dir / "request.json").write_text(json.dumps(self.metadata), encoding="utf-8")
        (request_dir / "objects.pack").write_bytes(self.pack)
        store._write(
            request_dir / "runs.json",
            [
                {
                    "id": "run-prior",
                    "request_id": "req-001",
                    "provider": "coderabbit",
                    "profile": "alice-example",
                    "status": "complete",
                    "launch_pid": os.getpid(),
                    "launch_started": process_started(os.getpid()),
                    "reason": None,
                    "retry_of": None,
                    "created_at_utc": "2026-01-01T00:00:00Z",
                }
            ],
        )
        request = self.request(run_id="run-002", profile="bob-example")
        request["digest"] = input_digest("bob-example", self.metadata, self.pack)
        self.service.handle(request)
        with patch("fluffle.grouped.GroupedReviews") as executor_type:

            def execute(request_id: str, runs: list[dict]) -> int:
                self.assertEqual(len(RequestStore(state).runs(request_id)), 2)
                RequestStore(state).update_run(request_id, runs[0]["id"], status="complete", reason=None)
                return 0

            executor_type.return_value.execute.side_effect = execute
            self.assertEqual(self.service.run_job("run-002", SimpleNamespace(), state, None, Path(self.temp.name)), 0)
        active = {
            "id": "run-active",
            "request_id": "req-001",
            "provider": "coderabbit",
            "profile": "alice-example",
            "status": "running",
        }
        RequestStore(state)._write(request_dir / "runs.json", [*RequestStore(state).runs("req-001"), active])
        busy_request = self.request(run_id="run-003", profile="alice-example")
        busy_request["digest"] = input_digest("alice-example", self.metadata, self.pack)
        self.service.handle(busy_request)
        with self.assertRaisesRegex(ConfigError, "already has an active attempt"):
            self.service.run_job("run-003", SimpleNamespace(), state, None, Path(self.temp.name))
        self.assertEqual(
            self.service.handle({"op": "status", "worker_id": "worker-a", "run_id": "run-003"})["status"], "failure"
        )
        store.update_run("req-001", "run-active", status="failure", worker_pid=99999999, docker_cleanup_confirmed=False)
        pending = self.request(run_id="run-004", profile="alice-example")
        pending["digest"] = input_digest("alice-example", self.metadata, self.pack)
        self.service.handle(pending)
        with self.assertRaisesRegex(ConfigError, "pending cleanup"):
            self.service.run_job("run-004", SimpleNamespace(), state, None, Path(self.temp.name))

    def test_run_job_keeps_an_already_registered_attempt(self) -> None:
        self.service.handle(self.request())
        state = State(self.root)
        request_dir = self.root / "data" / ".fluffle-requests" / "records" / "req-001"
        request_dir.mkdir(parents=True)
        (request_dir / "request.json").write_text(json.dumps(self.metadata), encoding="utf-8")
        (request_dir / "objects.pack").write_bytes(self.pack)
        existing_run = self.service._run_record(self.service._load_job("run-001"))
        RequestStore(state)._write(request_dir / "runs.json", [existing_run])
        with patch("fluffle.grouped.GroupedReviews") as executor_type:

            def execute(request_id: str, runs: list[dict]) -> int:
                self.assertEqual(len(RequestStore(state).runs(request_id)), 1)
                RequestStore(state).update_run(request_id, runs[0]["id"], status="complete", reason=None)
                return 0

            executor_type.return_value.execute.side_effect = execute
            self.assertEqual(self.service.run_job("run-001", SimpleNamespace(), state, None, Path(self.temp.name)), 0)

    def test_run_job_refuses_an_attempt_owned_by_another_profile(self) -> None:
        self.service.handle(self.request())
        state = State(self.root)
        store = RequestStore(state)
        record = store.records / "req-001"
        record.mkdir(parents=True)
        (record / "request.json").write_text(json.dumps(self.metadata), encoding="utf-8")
        attempt = self.service._run_record(self.service._load_job("run-001"))
        store._write(record / "runs.json", [dict(attempt, profile="bob-example")])
        with patch("fluffle.grouped.GroupedReviews") as grouped:
            with self.assertRaisesRegex(ConfigError, "attempt ID conflicts"):
                self.service.run_job("run-001", SimpleNamespace(), state, None, self.root)
        grouped.assert_not_called()

    def test_legacy_attempts_require_the_original_launcher_identity(self) -> None:
        self.service.handle(self.request())
        job = self.service._load_job("run-001")
        del job["attempt_id"]
        job.update(worker_pid=1000, worker_started="started")
        attempt = {
            "id": "run-001",
            "request_id": "req-001",
            "profile": "alice-example",
            "launch_pid": 1000,
            "launch_started": "started",
        }
        self.assertTrue(self.service._owns_attempt(job, attempt))
        self.assertFalse(self.service._owns_attempt(job, dict(attempt, launch_started="other")))

    def test_worker_checkout_root_requires_a_separate_filesystem(self) -> None:
        state = State(self.root)
        for run_id, path in (("run-001", self.root / "missing"), ("run-002", self.root)):
            self.service.handle(self.request(run_id=run_id))
            with self.assertRaisesRegex(ConfigError, "checkout-root.*separate filesystem"):
                self.service.run_job(run_id, SimpleNamespace(), state, None, self.root, checkout_root=path)

        checkout_root = self.root / "checkouts"
        checkout_root.mkdir()
        device = self.root.stat().st_dev
        stat = type(checkout_root).stat

        def mounted_stat(path: Path, **kwargs: object) -> object:
            result = stat(path, **kwargs)
            if path == checkout_root:
                return SimpleNamespace(st_dev=device + 1, st_mode=result.st_mode)
            return result

        self.service.handle(self.request(run_id="run-003"))
        with (
            patch.object(type(checkout_root), "stat", mounted_stat),
            patch("fluffle.grouped.GroupedReviews") as grouped,
        ):

            def execute(request_id: str, runs: list[dict]) -> int:
                RequestStore(state).update_run(request_id, runs[0]["id"], status="skipped", reason="no changes")
                return 0

            grouped.return_value.execute.side_effect = execute
            self.assertEqual(
                self.service.run_job("run-003", SimpleNamespace(), state, None, self.root, checkout_root=checkout_root),
                0,
            )
        self.assertEqual(grouped.call_args.kwargs["checkout_root"], checkout_root)
        status = self.service.handle({"op": "status", "worker_id": "worker-a", "run_id": "run-003"})
        self.assertEqual(status["reason"], "Review was skipped.")

    def test_stop_terminal_job_and_missing_request_record(self) -> None:
        self.service.handle(self.request())
        self.assertEqual(
            self.service.handle({"op": "stop", "worker_id": "worker-a", "run_id": "run-001"})["status"],
            "stopped",
        )
        self.assertEqual(
            self.service.handle({"op": "stop", "worker_id": "worker-a", "run_id": "run-001"})["status"],
            "stopped",
        )
        third = self.request(run_id="run-003")
        self.service.handle(third)
        with patch("fluffle.grouped.GroupedReviews") as grouped:
            self.service.stop_job("run-003", SimpleNamespace(), State(self.root), None, Path(self.temp.name))
        grouped.assert_not_called()
        second = self.request(run_id="run-002")
        self.service.handle(second)
        job_path = self.root / "worker" / "jobs" / "run-002.json"
        job = json.loads(job_path.read_text(encoding="utf-8"))
        job["status"] = "running"
        job_path.write_text(json.dumps(job), encoding="utf-8")
        state = State(self.root)
        request_dir = RequestStore(state).records / "req-001"
        request_dir.mkdir(parents=True)
        (request_dir / "request.json").write_text(json.dumps(self.metadata), encoding="utf-8")
        (request_dir / "runs.json").write_text('[{"id": "run-001"}]', encoding="utf-8")
        with patch("fluffle.grouped.GroupedReviews") as grouped:
            result = self.service.stop_job("run-002", SimpleNamespace(), state, None, Path(self.temp.name))
        grouped.assert_not_called()
        self.assertEqual(result["status"], "stopping")
        self.assertTrue(result["stop_requested"])
        self.assertFalse(state.cancel_marker("run-002").exists())
        self.assertFalse(state.cancel_marker(job["attempt_id"]).exists())

    def test_status_job_reconciles_a_dead_attempt_without_restarting(self) -> None:
        self.service.handle(self.request())
        state = State(self.root)
        request_dir = self.root / "data" / ".fluffle-requests" / "records" / "req-001"
        request_dir.mkdir(parents=True)
        (request_dir / "request.json").write_text(json.dumps(self.metadata), encoding="utf-8")
        run = dict(
            self.service._run_record(self.service._load_job("run-001")),
            status="running",
            worker_pid=99999999,
            worker_started="gone",
        )
        RequestStore(state)._write(request_dir / "runs.json", [run])
        job_path = self.root / "worker" / "jobs" / "run-001.json"
        job = json.loads(job_path.read_text(encoding="utf-8"))
        job.update(status="stopping", worker_pid=99999999, worker_started="gone")
        job_path.write_text(json.dumps(job), encoding="utf-8")
        settled = dict(run, status="stopped", reason="stopped by user", docker_cleanup_confirmed=True)
        with patch("fluffle.grouped.settle_abandoned", return_value=settled) as settle:
            result = self.service.status_job(
                "run-001", SimpleNamespace(), state, "rootless", Path(self.temp.name), image="sha256:" + "a" * 64
            )
        self.assertEqual(result["status"], "stopped")
        settle.assert_called_once()

        RequestStore(state)._write(request_dir / "runs.json", [dict(settled, status="complete", reason="success")])
        job_path.write_text(json.dumps(job), encoding="utf-8")
        with patch("fluffle.grouped.settle_abandoned") as settle:
            result = self.service.status_job("run-001", SimpleNamespace(), state, None, Path(self.temp.name))
        self.assertEqual(result["status"], "complete")
        settle.assert_not_called()

    def test_status_job_leaves_live_or_queued_work_alone(self) -> None:
        self.service.handle(self.request())
        with patch("fluffle.grouped.settle_abandoned") as settle:
            result = self.service.status_job("run-001", SimpleNamespace(), State(self.root), None, Path(self.temp.name))
        self.assertEqual(result["status"], "queued")
        settle.assert_not_called()

    def test_status_job_leaves_live_worker_and_settles_dead_worker_without_attempt(self) -> None:
        self.service.handle(self.request())
        job_path = self.root / "worker" / "jobs" / "run-001.json"
        job = json.loads(job_path.read_text(encoding="utf-8"))
        job.update(status="stopping", worker_pid=os.getpid(), worker_started=process_started(os.getpid()))
        job_path.write_text(json.dumps(job), encoding="utf-8")
        live = self.service.status_job("run-001", SimpleNamespace(), State(self.root), None, Path(self.temp.name))
        self.assertEqual(live["status"], "stopping")
        job.update(status="running", worker_pid=99999999, worker_started="gone")
        job_path.write_text(json.dumps(job), encoding="utf-8")
        missing = self.service.status_job("run-001", SimpleNamespace(), State(self.root), None, Path(self.temp.name))
        self.assertEqual(missing["status"], "failure")
        state = State(self.root)
        store = RequestStore(state)
        record = store.records / "req-001"
        record.mkdir(parents=True)
        store._write(record / "request.json", self.metadata)
        store._write(record / "runs.json", [])
        job_path.write_text(json.dumps(job), encoding="utf-8")
        no_attempt = self.service.status_job("run-001", SimpleNamespace(), state, None, Path(self.temp.name))
        self.assertEqual(no_attempt["status"], "failure")

    def test_status_job_skips_live_attempt_and_keeps_unresolved_cleanup(self) -> None:
        self.service.handle(self.request())
        state = State(self.root)
        request_dir = self.root / "data" / ".fluffle-requests" / "records" / "req-001"
        request_dir.mkdir(parents=True)
        (request_dir / "request.json").write_text(json.dumps(self.metadata), encoding="utf-8")
        active = self.service._run_record(self.service._load_job("run-001"))
        RequestStore(state)._write(request_dir / "runs.json", [active])
        job_path = self.root / "worker" / "jobs" / "run-001.json"
        job = json.loads(job_path.read_text(encoding="utf-8"))
        job.update(status="unknown", worker_pid=99999999, worker_started="gone")
        job_path.write_text(json.dumps(job), encoding="utf-8")
        unchanged = self.service.status_job("run-001", SimpleNamespace(), state, None, Path(self.temp.name))
        self.assertEqual(unchanged["status"], "unknown")

        active.update(status="running", worker_pid=99999999, worker_started="gone")
        RequestStore(state)._write(request_dir / "runs.json", [active])
        with patch("fluffle.grouped.settle_abandoned", return_value=dict(active, reason="cleanup pending")):
            unresolved = self.service.status_job("run-001", SimpleNamespace(), state, None, Path(self.temp.name))
        self.assertEqual(unresolved["status"], "unknown")

        pending_cleanup = dict(active, status="failure", docker_cleanup_confirmed=False)
        with patch("fluffle.grouped.settle_abandoned", return_value=pending_cleanup):
            unresolved = self.service.status_job("run-001", SimpleNamespace(), state, None, Path(self.temp.name))
        self.assertEqual(unresolved["status"], "unknown")

    def test_stop_job_uses_grouped_container_cleanup(self) -> None:
        self.service.handle(self.request())
        state = State(self.root)
        record = self.root / "data" / ".fluffle-requests" / "records" / "req-001"
        record.mkdir(parents=True)
        (record / "request.json").write_text(json.dumps(self.metadata), encoding="utf-8")
        store = RequestStore(state)
        attempt = self.service._run_record(self.service._load_job("run-001"))
        store._write(record / "runs.json", [dict(attempt, status="running")])
        job_path = self.root / "worker" / "jobs" / "run-001.json"
        job = json.loads(job_path.read_text(encoding="utf-8"))
        job["status"] = "running"
        job_path.write_text(json.dumps(job), encoding="utf-8")
        with patch("fluffle.grouped.GroupedReviews") as grouped:
            result = self.service.stop_job(
                "run-001", SimpleNamespace(), state, "rootless", Path(self.temp.name), image="sha256:" + "a" * 64
            )
        self.assertEqual(result["status"], "stopping")
        grouped.return_value.stop.assert_called_once_with("req-001", attempt["id"])

    def test_submit_rejects_untrusted_schema_and_content(self) -> None:
        cases = [
            ({"run_id": "../x"}, "run IDs"),
            ({"request_id": "../x"}, "invalid request or run id"),
            ({"request_id": "req.one"}, "invalid request or run id"),
            ({"run_id": "run.one"}, "invalid request or run id"),
            ({"profile": "missing"}, "not configured"),
            ({"digest": "G" * 64}, "lowercase SHA-256"),
            ({"input": None}, "metadata, pack_b64"),
            ({"input": {"metadata": self.metadata, "pack_b64": "!"}}, "invalid base64"),
        ]
        for changes, message in cases:
            with self.subTest(message=message):
                request = self.request()
                request.update(changes)
                with self.assertRaisesRegex(ConfigError, message):
                    self.service.handle(request)

        def reject(metadata: dict, message: str, *, pack: bytes | None = None, patch_bytes: bytes = b"") -> None:
            request = self.request()
            request["input"] = {
                "metadata": metadata,
                "pack_b64": base64.b64encode(self.pack if pack is None else pack).decode("ascii"),
                "patch_b64": base64.b64encode(patch_bytes).decode("ascii"),
            }
            request["digest"] = input_digest(
                "alice-example", metadata, self.pack if pack is None else pack, patch_bytes
            )
            with self.assertRaisesRegex(ConfigError, message):
                self.service.handle(request)

        bad = dict(self.metadata, id="different")
        reject(bad, "ID does not match")
        for key, value, expected in (
            ("repository", "../outside", "safe relative path"),
            ("repository", "nested/./checkout", "safe relative path"),
            ("branch", [], "branch metadata"),
            ("branch", "-option", "branch metadata"),
            ("provider_origin", "https://github.com/example/project?token=example-token", "credential-free"),
            ("local", "yes", "local-change flags"),
            ("include_untracked", True, "without local changes"),
            ("base", "--upload-pack", "object IDs"),
            ("object_format", "sha999", "object IDs"),
            ("object_format", [], "object IDs"),
            ("shallow", "not-a-commit", "shallow boundary"),
            ("pack_sha256", "0" * 64, "pack checksum"),
            ("patch_sha256", "0" * 64, "without local changes"),
        ):
            altered = dict(self.metadata, **{key: value})
            reject(altered, expected)
        with patch("fluffle.worker._MAX_METADATA", 1):
            with self.assertRaisesRegex(ConfigError, "metadata exceeds"):
                self.service.handle(self.request())
        local = dict(self.metadata, local=True, patch_sha256="0" * 64)
        reject(local, "patch checksum")
        reject(dict(self.metadata, github_account="alice-example!"), "valid account name")
        reject(dict(self.metadata, base=None), "required text fields")
        with patch("fluffle.worker.MAX_INPUT_BYTES", len(self.pack) - 1):
            with self.assertRaisesRegex(ConfigError, "exceeds the maximum size"):
                self.service.handle(self.request())
        empty = self.request()
        empty["input"]["pack_b64"] = ""
        with self.assertRaisesRegex(ConfigError, "empty or exceeds"):
            self.service.handle(empty)


if __name__ == "__main__":
    unittest.main()

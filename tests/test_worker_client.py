"""Remote client state and idempotence with an in-process worker transport."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fluffle import archive, worker_client
from fluffle.config import ConfigError
from fluffle.request_store import RequestStore
from fluffle.state import State, file_lock
from fluffle.worker import WorkerProfile, WorkerService
from fluffle.worker_ssh import SSHWorker
from tests.test_request_store import git


class WorkerClientTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        config = self.root / "gitconfig"
        config.write_text("", encoding="utf-8")
        config_override = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)})
        config_override.start()
        self.addCleanup(config_override.stop)
        self.repo = self.root / "checkout"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.name", "alice-example")
        git(self.repo, "config", "user.email", "alice@example.com")
        (self.repo / "example.txt").write_text("one\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "initial")
        self.state = State(self.root / "client")
        self.store = RequestStore(self.state)
        self.saved = self.store.create(self.repo, "examples/checkout", base="HEAD", github_account="alice-example")
        self.run_id = worker_client.run_id()
        self.endpoint = SSHWorker("worker.example.com", "worker", 22, self.root / "key", self.root / "pins", "worker-a")
        worker_state = State(self.root / "worker")
        worker_state.ensure_profile("team-a")
        self.service = WorkerService(
            worker_state.root, "worker-a", {"team-a": WorkerProfile(4, worker_state.auth_home("team-a"))}
        )

    def submit(self) -> dict:
        with patch.object(worker_client, "call_worker", side_effect=lambda _, request: self.service.handle(request)):
            return worker_client.submit(self.state, self.endpoint, self.saved["id"], self.run_id, "team-a")

    def test_local_app_snapshot_is_absent_from_worker_payload_and_archive(self) -> None:
        origin = "https://github.com/alice-example/app"
        git(self.repo, "remote", "add", "origin", origin)
        request = self.store.create(self.repo, "examples/checkout", base="HEAD")
        request_id = request["id"]
        marker = "private-review-snapshot"
        pull = {
            "number": 7,
            "url": origin + "/pull/7",
            "base": request["base"],
            "head": request["head"],
            "state": "open",
        }
        review = {
            "reviewer": marker,
            "url": pull["url"],
            "state": "APPROVED",
            "commit": request["head"],
            "scope": "current",
            "submitted_at": None,
            "comments": [],
        }
        self.store.save_hosted(
            request_id, {"repository": "alice-example/app", "pull_request": pull, "reviews": [review]}
        )
        self.assertIn(marker, json.dumps(self.store.hosted(request_id)))
        with patch.object(
            worker_client, "call_worker", side_effect=lambda _, request: self.service.handle(request)
        ) as send:
            worker_client.submit(self.state, self.endpoint, request_id, self.run_id, "team-a")
        payload = send.call_args.args[1]
        self.assertEqual(set(payload["input"]), {"metadata", "pack_b64", "patch_b64"})
        self.assertNotIn(marker, json.dumps(payload))
        for include in (False, True):
            dest = archive.create_archive(self.state, self.root / f"export-{include}", include_requests=include)
            files = archive.verify_archive(dest)["files"]
            self.assertIn(f"requests/{request_id}/request.json", files)
            self.assertEqual(f"requests/{request_id}/objects.pack" in files, include)
            self.assertNotIn(f"requests/{request_id}/hosted.json", files)
            for name in files:
                self.assertNotIn(marker.encode(), (dest / name).read_bytes())

    def test_expired_input_is_refused_before_transport(self) -> None:
        with file_lock(self.store.lock):
            self.store.expire_input(self.saved["id"], "2026-01-01T00:00:00Z")
        with patch.object(worker_client, "call_worker") as call, self.assertRaisesRegex(ConfigError, "expired"):
            worker_client.submit(self.state, self.endpoint, self.saved["id"], self.run_id, "team-a")
        call.assert_not_called()

    def test_resubmitted_input_uses_same_attempt_and_publishes_once(self) -> None:
        first = self.submit()
        self.assertEqual(self.submit(), first)
        self.assertEqual(first["status"], "queued")
        with patch.object(worker_client, "call_worker", side_effect=lambda _, request: self.service.handle(request)):
            self.assertEqual(worker_client.operation(self.state, self.endpoint, "status", self.run_id), first)
            with self.assertRaisesRegex(ConfigError, "no confirmed terminal"):
                worker_client.operation(self.state, self.endpoint, "fetch", self.run_id)
        with (
            patch.object(worker_client, "call_worker", return_value={"run": first}),
            self.assertRaisesRegex(ConfigError, "has not finished"),
        ):
            worker_client.operation(self.state, self.endpoint, "fetch", self.run_id)
        response = {
            "run": {**first, "status": "complete"},
            "artifacts": {"report.txt": base64.b64encode(b"saved finding").decode()},
        }
        with patch.object(worker_client, "call_worker", return_value=response):
            result = worker_client.operation(self.state, self.endpoint, "fetch", self.run_id)
            self.assertEqual(worker_client.operation(self.state, self.endpoint, "fetch", self.run_id), result)
        self.assertEqual((Path(result["path"]) / "report.txt").read_bytes(), b"saved finding")

    def test_outbox_survives_connection_failure_and_keeps_route(self) -> None:
        with patch.object(worker_client, "call_worker", side_effect=ConfigError("connection lost")):
            with self.assertRaisesRegex(ConfigError, "connection lost"):
                worker_client.submit(self.state, self.endpoint, self.saved["id"], self.run_id, "team-a")
        self.assertEqual(self.submit()["status"], "queued")
        with self.assertRaisesRegex(ConfigError, "reserved for a different"):
            worker_client.submit(self.state, self.endpoint, self.saved["id"], self.run_id, "team-b")
        other = SSHWorker("other.example.com", "worker", 22, self.root / "key", self.root / "pins", "worker-b")
        with self.assertRaisesRegex(ConfigError, "selected for this run"):
            worker_client.operation(self.state, other, "status", self.run_id)

    def test_rejects_corrupt_or_legacy_input_without_connecting(self) -> None:
        record = self.store.records / self.saved["id"]
        path = record / "request.json"
        metadata = json.loads(path.read_text())
        (record / "objects.pack").write_bytes(b"damaged")
        with patch.object(worker_client, "call_worker") as transport:
            with self.assertRaisesRegex(ConfigError, "failed checksum"):
                worker_client.submit(self.state, self.endpoint, self.saved["id"], self.run_id, "team-a")
            metadata.pop("pack_sha256")
            path.write_text(json.dumps(metadata))
            with self.assertRaisesRegex(ConfigError, "predates verified capture"):
                worker_client.submit(self.state, self.endpoint, self.saved["id"], self.run_id, "team-a")
            transport.assert_not_called()
        with self.assertRaisesRegex(ConfigError, "too large"):
            worker_client._read_bytes(record / "objects.pack", 1)

    def test_verifies_local_patch_before_submission(self) -> None:
        (self.repo / "example.txt").write_text("two\n")
        self.saved = self.store.create(self.repo, "examples/checkout", base="HEAD", local=True)
        self.assertEqual(self.submit()["status"], "queued")
        (self.store.records / self.saved["id"] / "changes.patch").write_bytes(b"changed")
        with self.assertRaisesRegex(ConfigError, "failed checksum"):
            self.submit()

    def test_refuses_unsolicited_runs_and_invalid_worker_artifacts(self) -> None:
        with self.assertRaisesRegex(ConfigError, "No local submission"):
            worker_client.operation(self.state, self.endpoint, "fetch", self.run_id)
        with self.assertRaisesRegex(ConfigError, "Use the run ID"):
            worker_client.operation(self.state, self.endpoint, "fetch", "../wrong")
        first = self.submit()
        terminal = {**first, "status": "complete"}
        for response, error in (
            ({"error": "private error"}, "Worker rejected"),
            ({"run": {**terminal, "profile": "team-b"}}, "does not match"),
            ({"run": terminal, "artifacts": {"../unsafe": ""}}, "invalid artifact list"),
            ({"run": terminal, "artifacts": {"run.log": "!"}}, "invalid encoded artifact"),
        ):
            with (
                self.subTest(error=error),
                patch.object(worker_client, "call_worker", return_value=response),
                self.assertRaisesRegex(ConfigError, error),
            ):
                worker_client.operation(self.state, self.endpoint, "fetch", self.run_id)

"""Durable, local state for the explicitly configured remote Docker worker.

The SSH adapter passes one bounded JSON envelope to :class:`WorkerService`.  This module owns
validation, idempotent admission, private input storage and lifecycle records; transport code never
chooses a command, mount, credential path, or Docker argument.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fluffle import docker
from fluffle.config import ConfigError, check_profile_name
from fluffle.request_store import RequestStore, valid_branch, validate_request_id
from fluffle.state import State, ensure_private_dir, file_lock, pid_alive, process_started, restrict, utc_iso

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_MAX_ENVELOPE = 32 * 1024 * 1024  # 20 MiB in base64, plus bounded metadata
MAX_INPUT_BYTES = 20 * 1024 * 1024
_MAX_METADATA = 1024 * 1024
_MAX_FETCH_BYTES = 90 * 1024 * 1024
_TERMINAL = {"complete", "skipped", "failure", "stopped", "refused"}
_METADATA_KEYS = frozenset(
    {
        "id",
        "repository",
        "provider_origin",
        "base",
        "head",
        "local",
        "include_untracked",
        "patch_sha256",
        "created_at_utc",
        "branch",
        "shallow",
        "object_format",
        "pack_sha256",
    }
)
_OPTIONAL_METADATA_KEYS = frozenset({"github_account"})


@dataclass(frozen=True)
class WorkerProfile:
    """Server-side policy for one profile. Credentials never appear in client requests."""

    limit: int
    credential_home: Path


def input_digest(profile: str, metadata: dict[str, Any], pack: bytes, patch: bytes = b"") -> str:
    """Digest the exact frozen input and the server-selected profile."""
    prefix = json.dumps(
        {"profile": profile, "metadata": metadata}, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(prefix.encode("utf-8") + b"\0" + pack + b"\0" + patch).hexdigest()


def _open_without_links(path: str, flags: int) -> int:
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


def _sync_directory(path: Path) -> None:
    if os.name == "nt":  # pragma: no cover - Windows cannot fsync a directory with os.open
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class WorkerService:
    """Handle a single request from the forced SSH command against durable private state."""

    def __init__(self, root: Path, worker_id: str, profiles: dict[str, WorkerProfile]) -> None:
        if not isinstance(worker_id, str) or not _ID.fullmatch(worker_id):
            raise ConfigError("Worker ID must contain only letters, digits, dots, underscores, or hyphens.")
        configured_root = Path(root).expanduser().absolute()
        self.root = configured_root.resolve()
        if not profiles:
            raise ConfigError("Configure at least one worker profile before starting the worker service.")
        for name, profile in profiles.items():
            check_profile_name(name)
            if not isinstance(profile, WorkerProfile) or type(profile.limit) is not int or profile.limit < 1:
                raise ConfigError(f"Worker profile '{name}' needs a positive hourly review target.")
            credential_path = Path("secrets") / name / "home"
            credential_home = self.root / credential_path
            configured_home = Path(profile.credential_home).expanduser().absolute()
            if configured_home not in (configured_root / credential_path, credential_home):
                raise ConfigError(
                    f"Worker credentials for profile '{name}' must use its private Fluffle credential home."
                )
            if any(
                path.is_symlink() for path in (self.root / "secrets", self.root / "secrets" / name, credential_home)
            ):
                raise ConfigError(f"Worker credentials for profile '{name}' cannot use symbolic links.")
            if not credential_home.is_dir():
                raise ConfigError(f"Worker credentials for profile '{name}' are missing; sign in on the worker first.")
        self.worker_id = worker_id
        self.profiles = dict(profiles)
        self.jobs = self.root / "worker" / "jobs"
        self.inputs = self.root / "worker" / "inputs"
        self.lock = self.root / "worker" / ".lock"
        ensure_private_dir(self.jobs)
        ensure_private_dir(self.inputs)
        restrict(self.root / "worker", 0o700)

    def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        """Validate and dispatch one request. All failures use a stable, non-sensitive message."""
        if not isinstance(request, dict):
            raise ConfigError("Worker request must be a JSON object.")
        try:
            size = len(json.dumps(request, ensure_ascii=False).encode("utf-8"))
        except (TypeError, ValueError, RecursionError):
            raise ConfigError("Worker request is not valid JSON data.") from None
        if size > _MAX_ENVELOPE:
            raise ConfigError("Worker request exceeds the maximum size.")
        if request.get("worker_id") != self.worker_id:
            raise ConfigError("Worker ID does not match this server.")
        op = request.get("op")
        if op == "submit":
            return self._submit(request)
        if not isinstance(op, str) or op not in {"status", "stop", "fetch"}:
            raise ConfigError("Worker operation must be submit, status, stop, or fetch.")
        run_id = self._run_id(request.get("run_id"))
        if op == "status":
            return self._status(run_id)
        if op == "stop":
            return self._stop(run_id)
        return self._fetch(run_id)

    def _submit(self, request: dict[str, Any]) -> dict[str, Any]:
        run_id = self._run_id(request.get("run_id"))
        validate_request_id(run_id)
        request_id = validate_request_id(request.get("request_id"))
        profile = request.get("profile")
        if not isinstance(profile, str) or profile not in self.profiles:
            raise ConfigError("The selected profile is not configured on this worker.")
        supplied_digest = request.get("digest")
        if not isinstance(supplied_digest, str) or not _DIGEST.fullmatch(supplied_digest):
            raise ConfigError("Worker input digest must be a lowercase SHA-256 value.")
        envelope = request.get("input")
        if not isinstance(envelope, dict) or set(envelope) - {"metadata", "pack_b64", "patch_b64"}:
            raise ConfigError("Worker input must contain metadata, pack_b64, and optional patch_b64 only.")
        metadata = envelope.get("metadata")
        if not isinstance(metadata, dict) or frozenset(metadata) not in {
            _METADATA_KEYS,
            _METADATA_KEYS | _OPTIONAL_METADATA_KEYS,
        }:
            raise ConfigError("Frozen request metadata has an invalid schema.")
        if metadata.get("id") != request_id:
            raise ConfigError("Frozen request metadata ID does not match request_id.")
        if any(not isinstance(metadata.get(key), str) for key in ("repository", "base", "head", "created_at_utc")):
            raise ConfigError("Frozen request metadata is missing required text fields.")
        object_format = metadata.get("object_format")
        oid_length = {"sha1": 40, "sha256": 64}.get(object_format) if isinstance(object_format, str) else None
        if oid_length is None or any(
            not isinstance(metadata.get(key), str) or not re.fullmatch(rf"[0-9a-f]{{{oid_length}}}", metadata[key])
            for key in ("base", "head")
        ):
            raise ConfigError("Frozen base and head must be verified Git object IDs.")
        shallow = metadata.get("shallow")
        if not isinstance(shallow, str) or any(
            not re.fullmatch(rf"[0-9a-f]{{{oid_length}}}", item) for item in shallow.splitlines()
        ):
            raise ConfigError("Frozen shallow boundary contains invalid Git object IDs.")
        repository = metadata["repository"]
        if repository != "." and ("\\" in repository or any(part in {"", ".", ".."} for part in repository.split("/"))):
            raise ConfigError("Frozen repository key must be a safe relative path.")
        branch = metadata.get("branch")
        if not isinstance(branch, str) or (branch and not valid_branch(self.root, branch)):
            raise ConfigError("Frozen branch metadata is invalid.")
        origin = metadata.get("provider_origin")
        if not isinstance(origin, str) or (
            origin and not re.fullmatch(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", origin)
        ):
            raise ConfigError("Frozen provider origin must be a credential-free GitHub HTTPS URL.")
        account = metadata.get("github_account")
        if account is not None and (
            not isinstance(account, str)
            or not re.fullmatch(r"(?:[A-Za-z0-9]|[A-Za-z0-9][A-Za-z0-9-]{0,37}[A-Za-z0-9])", account)
        ):
            raise ConfigError("Frozen GitHub account must be a valid account name.")
        if type(metadata.get("local")) is not bool or type(metadata.get("include_untracked")) is not bool:
            raise ConfigError("Frozen request metadata has invalid local-change flags.")
        if metadata["include_untracked"] and not metadata["local"]:
            raise ConfigError("Frozen request cannot include untracked files without local changes.")
        if len(json.dumps(metadata, ensure_ascii=False).encode("utf-8")) > _MAX_METADATA:
            raise ConfigError("Frozen request metadata exceeds the maximum size.")
        try:
            pack = base64.b64decode(envelope.get("pack_b64", ""), validate=True)
            patch = base64.b64decode(envelope.get("patch_b64", ""), validate=True)
        except (ValueError, TypeError):
            raise ConfigError("Worker input contains invalid base64 data.") from None
        if not pack or len(pack) + len(patch) > MAX_INPUT_BYTES:
            raise ConfigError("Frozen Git input is empty or exceeds the maximum size.")
        if (
            not isinstance(metadata.get("pack_sha256"), str)
            or hashlib.sha256(pack).hexdigest() != metadata["pack_sha256"]
        ):
            raise ConfigError("Frozen Git pack checksum does not match its metadata.")
        patch_digest = metadata.get("patch_sha256")
        if metadata["local"]:
            if not isinstance(patch_digest, str) or hashlib.sha256(patch).hexdigest() != patch_digest:
                raise ConfigError("Frozen patch checksum does not match its metadata.")
        elif patch or patch_digest is not None:
            raise ConfigError("Frozen request without local changes cannot contain a patch.")
        actual_digest = input_digest(profile, metadata, pack, patch)
        if actual_digest != supplied_digest:
            raise ConfigError("Worker input digest verification failed.")
        final = self.jobs / f"{run_id}.json"
        with file_lock(self.lock):
            if final.exists():
                row = self._read(final)
                if (
                    row.get("digest") != actual_digest
                    or row.get("profile") != profile
                    or row.get("request_id") != request_id
                ):
                    raise ConfigError("Run ID was already admitted with different input.")
                _sync_directory(self.jobs)
                return self._public(row)
            input_dir = self.inputs / run_id
            if input_dir.exists():
                shutil.rmtree(input_dir)
            with tempfile.TemporaryDirectory(prefix=".submit-", dir=self.inputs) as temporary:
                staged = Path(temporary) / run_id
                ensure_private_dir(staged)
                self._write(staged / "metadata.json", metadata)
                self._write_bytes(staged / "objects.pack", pack)
                if metadata["local"]:
                    self._write_bytes(staged / "changes.patch", patch)
                _sync_directory(staged)
                staged.rename(input_dir)
            _sync_directory(self.inputs)
            _sync_directory(self.root / "worker")
            _sync_directory(self.root)
            row = {
                "run_id": run_id,
                "attempt_id": f"remote-{secrets.token_hex(16)}",
                "request_id": request_id,
                "profile": profile,
                "digest": actual_digest,
                "status": "queued",
                "created_at": time.time(),
                "input_dir": str(input_dir),
                "stop_requested": False,
            }
            self._write(final, row)
        return self._public(row)

    def run_job(
        self,
        run_id: str,
        config: Any,
        state: State,
        context: str | None,
        source_dir: Path,
        *,
        image: str | None = None,
        checkout_root: Path | None = None,
    ) -> int:
        """Run one admitted frozen request through the existing grouped Docker coordinator.

        The caller is the detached ``worker _run`` process, so it remains alive after the SSH
        connection ends. The request store is reconstructed before dispatch, making restart
        recovery and the original run ID durable.
        """
        run_id = self._run_id(run_id)
        with file_lock(self.lock):
            row = self._load_job(run_id)
            if row["status"] != "queued":
                return 0 if row["status"] in {"complete", "skipped"} else 1
            if "attempt_id" not in row:
                row["attempt_id"] = f"remote-{secrets.token_hex(16)}"
            row["status"] = "running"
            row["worker_pid"] = os.getpid()
            row["worker_started"] = process_started(os.getpid())
            self._write(self.jobs / f"{run_id}.json", row)

        from fluffle.grouped import GroupedReviews, terminal_cleanup_pending

        try:
            if image is not None:
                docker.verify_worker_runtime(context, image)
            if checkout_root is not None:
                checkout_root = checkout_root.expanduser().resolve()
                if not checkout_root.is_dir() or checkout_root.stat().st_dev == self.root.stat().st_dev:
                    raise ConfigError("Set --checkout-root to a private directory on a separate filesystem.")
            store, selected = self._prepare_claimed(row, state)
        except Exception as exc:
            self._publish_result(run_id, "failure", str(exc))
            raise

        request_id = row["request_id"]
        try:
            executor = GroupedReviews(
                config, state, context, Path(source_dir), image=image, checkout_root=checkout_root
            )
            code = executor.execute(request_id, [selected])
            current = next(item for item in store.runs(request_id) if self._owns_attempt(row, item))
            status = "recovering" if terminal_cleanup_pending(current) else current["status"]
            self._publish_result(run_id, status, current.get("reason"))
        except Exception as exc:
            self._publish_result(run_id, "unknown", str(exc))
            raise
        return code

    def _publish_result(self, run_id: str, status: str, reason: str | None) -> dict[str, Any]:
        with file_lock(self.lock):
            row = self._load_job(run_id)
            row["status"] = status
            row["reason"] = reason
            self._write(self.jobs / f"{run_id}.json", row)
            if status in _TERMINAL:
                shutil.rmtree(self.inputs / run_id, ignore_errors=True)
        return self._public(row)

    def _prepare_claimed(self, row: dict[str, Any], state: State) -> tuple[RequestStore, dict]:
        from fluffle.grouped import terminal_cleanup_pending

        run_id = row["run_id"]
        request_id = row["request_id"]
        input_dir = Path(row["input_dir"])
        metadata = json.loads((input_dir / "metadata.json").read_text(encoding="utf-8"))
        try:
            pack = (input_dir / "objects.pack").read_bytes()
            patch = (input_dir / "changes.patch").read_bytes() if metadata.get("local") else b""
        except OSError as exc:
            raise ConfigError(f"Worker's frozen Git input cannot be read: {exc}") from None
        if (
            metadata.get("id") != request_id
            or hashlib.sha256(pack).hexdigest() != metadata.get("pack_sha256")
            or (metadata.get("local") and hashlib.sha256(patch).hexdigest() != metadata.get("patch_sha256"))
            or input_digest(row["profile"], metadata, pack, patch) != row["digest"]
        ):
            raise ConfigError("Worker's frozen Git input failed checksum verification; refusing to run it.")
        if Path(state.root).resolve() != self.root.resolve():
            raise ConfigError("Worker state root does not match the configured Fluffle state directory.")
        store = RequestStore(state)
        record = store.records / request_id
        with file_lock(store.lock):
            if record.exists() and (record / "request.json").exists():
                existing = json.loads((record / "request.json").read_text(encoding="utf-8"))
                if existing != metadata:
                    raise ConfigError("Worker request ID conflicts with existing private request state.")
                runs = store.runs(request_id)
                existing_run = next((item for item in runs if item.get("id") == row["attempt_id"]), None)
                if existing_run is not None and not self._owns_attempt(row, existing_run):
                    raise ConfigError("Worker attempt ID conflicts with existing private request state.")
                if existing_run is None:
                    busy = any(
                        item.get("profile") == row["profile"]
                        and (item.get("status") in {"pending", "running"} or terminal_cleanup_pending(item))
                        for item in runs
                    )
                    if busy:
                        raise ConfigError(
                            "This profile already has an active attempt or pending cleanup for this frozen request."
                        )
                    store._write(record / "runs.json", [*runs, self._run_record(row)])
            else:
                ensure_private_dir(store.records)
                with tempfile.TemporaryDirectory(prefix=".worker-capture-", dir=store.records) as temporary:
                    staged = Path(temporary) / request_id
                    staged.mkdir(mode=0o700)
                    self._write(staged / "request.json", metadata)
                    self._write_bytes(staged / "objects.pack", pack)
                    if metadata["local"]:
                        self._write_bytes(staged / "changes.patch", patch)
                    store._write(staged / "runs.json", [self._run_record(row)])
                    staged.rename(record)
        runs = store.runs(request_id)
        selected = next((item for item in runs if self._owns_attempt(row, item)), None)
        if selected is None:
            raise ConfigError("Worker run ID is missing from its saved request.")
        with file_lock(self.lock):
            if self._load_job(run_id)["stop_requested"]:
                state.request_cancel(selected["id"])
        return store, selected

    def _owns_attempt(self, job: dict[str, Any], attempt: dict[str, Any]) -> bool:
        if attempt.get("request_id") != job["request_id"] or attempt.get("profile") != job["profile"]:
            return False
        if "attempt_id" in job:
            return attempt.get("id") == job["attempt_id"] and attempt.get("worker_digest") == job["digest"]
        # Older workers used the client run ID. The detached launcher identity binds those records.
        return (
            attempt.get("id") == job["run_id"]
            and type(job.get("worker_pid")) is int
            and bool(job.get("worker_started"))
            and attempt.get("launch_pid") == job["worker_pid"]
            and attempt.get("launch_started") == job["worker_started"]
        )

    def _run_record(self, job: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": job["attempt_id"],
            "request_id": job["request_id"],
            "worker_digest": job["digest"],
            "provider": "coderabbit",
            "profile": job["profile"],
            "status": "pending",
            "launch_pid": os.getpid(),
            "launch_started": process_started(os.getpid()),
            "reason": None,
            "retry_of": None,
            "created_at_utc": utc_iso(),
        }

    def _status(self, run_id: str) -> dict[str, Any]:
        with file_lock(self.lock):
            row = self._load_job(run_id)
            if row["status"] in {"running", "stopping"}:
                pid = row.get("worker_pid")
                started = row.get("worker_started")
                if type(pid) is not int or not pid_alive(pid) or process_started(pid) != started:
                    row["status"] = "unknown"
                    row["reason"] = (
                        "Worker process ended before recording a terminal result; inspect Docker before retrying."
                    )
                    self._write(self.jobs / f"{run_id}.json", row)
            return self._public(row)

    def status_job(
        self,
        run_id: str,
        config: Any,
        state: State,
        context: str | None,
        source_dir: Path,
        *,
        image: str | None = None,
    ) -> dict[str, Any]:
        """Reconcile an attempt after its detached worker exits, without starting it again."""
        from fluffle.grouped import abandoned_run, recovery_history, settle_abandoned, terminal_cleanup_pending

        run_id = self._run_id(run_id)
        response = self._status(run_id)
        job = self._load_job(run_id)
        if response["status"] not in {"failure", "recovering", "stopping", "unknown"}:
            return response
        worker_pid = job.get("worker_pid")
        if (
            type(worker_pid) is int
            and pid_alive(worker_pid)
            and process_started(worker_pid) == job.get("worker_started")
        ):
            return response
        store = RequestStore(state)
        request_id = job["request_id"]
        record = store.records / request_id
        runs = store.runs(request_id) if (record / "request.json").is_file() else []
        attempt = next((item for item in runs if self._owns_attempt(job, item)), None)
        if attempt is None:
            if response["status"] == "failure":
                return response
            return self._publish_result(run_id, "failure", "Worker exited before review dispatch.")
        settled = attempt
        if abandoned_run(attempt) or terminal_cleanup_pending(attempt):
            settled = settle_abandoned(state, store, request_id, attempt, context, recovery_history(state))
        if settled.get("status") in _TERMINAL and not terminal_cleanup_pending(settled):
            return self._publish_result(run_id, settled["status"], settled.get("reason"))
        return response

    def _stop(self, run_id: str) -> dict[str, Any]:
        with file_lock(self.lock):
            row = self._load_job(run_id)
            if row["status"] in {"queued", "running", "stopping", "unknown"}:
                row["stop_requested"] = True
                prior = row["status"]
                row["status"] = "stopped" if prior == "queued" else "stopping"
                self._write(self.jobs / f"{run_id}.json", row)
                if prior == "queued":
                    shutil.rmtree(self.inputs / run_id, ignore_errors=True)
            return self._public(row)

    def stop_job(
        self,
        run_id: str,
        config: Any,
        state: State,
        context: str | None,
        source_dir: Path,
        *,
        image: str | None = None,
    ) -> dict[str, Any]:
        """Stop a job and ask GroupedReviews to stop or clean up its exact attempt container."""
        from fluffle.grouped import GroupedReviews

        run_id = self._run_id(run_id)
        result = self._stop(run_id)
        if result["status"] != "stopping":
            return result
        store = RequestStore(state)
        request_id = result["request_id"]
        job = self._load_job(run_id)
        attempt = next((item for item in store.runs(request_id) if self._owns_attempt(job, item)), None)
        if attempt is not None:
            GroupedReviews(config, state, context, source_dir, image=image).stop(request_id, attempt["id"])
        return result

    def _fetch(self, run_id: str) -> dict[str, Any]:
        row = self._load_job(run_id)
        if row["status"] not in _TERMINAL:
            raise ConfigError(
                "Worker run has no confirmed terminal result; check its status before fetching artifacts."
            )
        result: dict[str, Any] = {"worker_id": self.worker_id, "run": self._public(row), "artifacts": {}}
        state = State(self.root)
        attempts = RequestStore(state).runs(row["request_id"])
        attempt = next((item for item in attempts if self._owns_attempt(row, item)), None)
        if attempt is None:
            return result
        attempt_id = attempt["id"]
        artifact_paths = {
            "report.txt": state.review_dir(row["profile"]) / f"{attempt_id}.txt",
            "run.log": state.retained_log(attempt_id),
            "evidence.json": state.data_dir / "evidence" / f"{attempt_id}.json",
        }
        total = 0
        for name, path in artifact_paths.items():
            # A review's container can write its report folder, so a link there must not reach another file.
            try:
                before = path.lstat()
                if not stat.S_ISREG(before.st_mode):
                    continue
                with open(path, "rb", opener=_open_without_links) as artifact:
                    opened = os.fstat(artifact.fileno())
                    if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
                        continue
                    content = artifact.read(_MAX_FETCH_BYTES - total + 1)
            except OSError as exc:
                # A report may disappear or turn into a link between lstat and the no-follow open.
                if exc.errno in (errno.ENOENT, errno.ELOOP, errno.ENOTDIR):
                    continue
                raise
            if len(content) > _MAX_FETCH_BYTES - total:
                raise ConfigError("A worker artifact exceeds the safe transfer limit; retrieve it from worker storage.")
            total += len(content)
            result["artifacts"][name] = base64.b64encode(content).decode("ascii")
        return result

    def _load_job(self, run_id: str) -> dict[str, Any]:
        path = self.jobs / f"{run_id}.json"
        if not path.is_file():
            raise ConfigError("Worker run ID was not found.")
        row = self._read(path)
        if row["profile"] not in self.profiles:
            raise ConfigError("Worker run ID was not found.")
        return row

    def _run_id(self, value: object) -> str:
        if not isinstance(value, str) or not _ID.fullmatch(value):
            raise ConfigError("Worker run IDs must contain only letters, digits, dots, underscores, or hyphens.")
        return value

    def _public(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "worker_id": self.worker_id,
            "run_id": row["run_id"],
            "request_id": row["request_id"],
            "profile": row["profile"],
            "digest": row["digest"],
            "status": row["status"],
            "stop_requested": row["stop_requested"],
            "reason": self._public_reason(row),
        }

    def _public_reason(self, row: dict[str, Any]) -> str | None:
        if not row.get("reason"):
            return None
        return {
            "complete": "Review complete.",
            "skipped": "Review was skipped.",
            "failure": "Review failed; inspect the worker log.",
            "refused": "Review was refused by a quota or provider limit.",
            "stopped": "Review was stopped.",
            "recovering": "Docker cleanup is pending. Check status again before fetching.",
            "unknown": "Worker outcome is unknown; check Docker and the worker log before retrying.",
        }.get(row.get("status"), "Worker could not confirm a terminal result.")

    def _read(self, path: Path) -> dict[str, Any]:
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ConfigError(
                "Worker job state is unreadable; repair private worker state before continuing."
            ) from None
        if not isinstance(row, dict):
            raise ConfigError("Worker job state is invalid; repair private worker state before continuing.")
        return row

    def _write(self, path: Path, value: object) -> None:
        ensure_private_dir(path.parent)
        temporary = path.with_name(path.name + ".tmp")
        with temporary.open("w", encoding="utf-8") as file:
            restrict(temporary, 0o600)
            file.write(json.dumps(value, sort_keys=True))
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)

    def _write_bytes(self, path: Path, value: bytes) -> None:
        with path.open("wb") as file:
            restrict(path, 0o600)
            file.write(value)
            file.flush()
            os.fsync(file.fileno())

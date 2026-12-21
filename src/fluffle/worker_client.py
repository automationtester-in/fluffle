"""Submit frozen requests and retain remote results in the client's private state."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import tempfile
from pathlib import Path

from fluffle.config import ConfigError, check_profile_name
from fluffle.request_store import RequestStore, expired_input_message
from fluffle.state import State, ensure_private_dir, file_lock, restrict
from fluffle.worker import MAX_INPUT_BYTES, input_digest
from fluffle.worker_ssh import SSHWorker, call_worker

_RUN = re.compile(r"run-[0-9a-f]{32}")
_ARTIFACT_NAMES = {"report.txt", "run.log", "evidence.json"}
_ACTIVE = {"queued", "running", "stopping", "recovering", "unknown"}


def run_id() -> str:
    return f"run-{secrets.token_hex(16)}"


def _read_bytes(path: Path, limit: int) -> bytes:
    with path.open("rb") as file:
        data = file.read(limit + 1)
    if len(data) > limit:
        raise ConfigError("Saved input is too large for one worker submission.")
    return data


def _route(endpoint: SSHWorker) -> dict:
    return {"worker_id": endpoint.worker_id, "host": endpoint.host, "port": endpoint.port, "user": endpoint.user}


def _outbox(state: State, attempt: str) -> Path:
    if not _RUN.fullmatch(attempt):
        raise ConfigError("Use the run ID printed when preparing the remote submission.")
    return state.root / "worker-outbox" / f"{attempt}.json"


def _record(path: Path, value: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        staging = Path(file.name)
    try:
        staging.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
        staging.replace(path)
    finally:
        staging.unlink(missing_ok=True)


def _matches(remote: dict, expected: dict, attempt: str) -> None:
    if (
        not isinstance(remote, dict)
        or remote.get("run_id") != attempt
        or any(remote.get(key) != expected[key] for key in ("request_id", "profile", "digest"))
    ):
        raise ConfigError("Worker result does not match the submitted run.")


def _call(endpoint: SSHWorker, request: dict) -> dict:
    response = call_worker(endpoint, {"worker_id": endpoint.worker_id, **request})
    if response.get("error"):
        raise ConfigError("Worker rejected the operation. Check its private service log and attempt status.")
    return response


def submit(state: State, endpoint: SSHWorker, request_id: str, attempt: str, profile: str) -> dict:
    """Remember the route and input before transport, so a reconnect can resend the same attempt."""
    check_profile_name(profile)
    path = _outbox(state, attempt)
    store = RequestStore(state)
    if store.read(request_id).get("input_expired_at") is not None:
        raise ConfigError(expired_input_message(request_id))
    folder = store.records / request_id
    metadata = json.loads(_read_bytes(folder / "request.json", 1024 * 1024))
    if not metadata.get("pack_sha256"):
        raise ConfigError("This request predates verified capture. Prepare a new request for the worker.")
    pack = _read_bytes(folder / "objects.pack", MAX_INPUT_BYTES)
    patch = _read_bytes(folder / "changes.patch", MAX_INPUT_BYTES - len(pack)) if metadata["local"] else b""
    if hashlib.sha256(pack).hexdigest() != metadata["pack_sha256"] or (
        metadata["local"] and hashlib.sha256(patch).hexdigest() != metadata["patch_sha256"]
    ):
        raise ConfigError("Saved input failed checksum verification. Prepare a new request for the worker.")
    digest = input_digest(profile, metadata, pack, patch)
    expected = {**_route(endpoint), "request_id": request_id, "profile": profile, "digest": digest}
    ensure_private_dir(path.parent)
    with file_lock(path.with_suffix(".lock")):
        if path.is_file():
            if json.loads(path.read_text(encoding="utf-8")) != expected:
                raise ConfigError("This run ID is already reserved for a different worker or input.")
        else:
            _record(path, expected)

    response = _call(
        endpoint,
        {
            "op": "submit",
            "run_id": attempt,
            "request_id": request_id,
            "profile": profile,
            "digest": digest,
            "input": {
                "metadata": metadata,
                "pack_b64": base64.b64encode(pack).decode("ascii"),
                "patch_b64": base64.b64encode(patch).decode("ascii"),
            },
        },
    )
    _matches(response, expected, attempt)
    return response


def operation(state: State, endpoint: SSHWorker, op: str, attempt: str) -> dict:
    """Query the recorded worker and publish fetched artifacts atomically."""
    path = _outbox(state, attempt)
    if not path.is_file():
        raise ConfigError("No local submission was recorded for this run ID.")
    expected = json.loads(path.read_text(encoding="utf-8"))
    if any(expected.get(key) != value for key, value in _route(endpoint).items()):
        raise ConfigError("Use the enrolled worker selected for this run.")
    response = _call(endpoint, {"op": op, "run_id": attempt})
    if op != "fetch":
        _matches(response, expected, attempt)
        return response

    remote = response.get("run")
    _matches(remote, expected, attempt)
    if remote.get("status") in _ACTIVE:
        raise ConfigError("Worker has not finished the run. Check its status before fetching.")
    artifacts = response.get("artifacts")
    if not isinstance(artifacts, dict) or set(artifacts) - _ARTIFACT_NAMES:
        raise ConfigError("Worker sent an invalid artifact list.")
    destination = state.root / "remote-runs" / attempt
    ensure_private_dir(destination.parent)
    with file_lock(path.with_suffix(".lock")):
        if not destination.is_dir():
            with tempfile.TemporaryDirectory(prefix=".download-", dir=destination.parent) as temp:
                staging = ensure_private_dir(Path(temp) / attempt)
                for name, value in artifacts.items():
                    try:
                        data = base64.b64decode(value, validate=True)
                    except (TypeError, ValueError):
                        raise ConfigError("Worker sent an invalid encoded artifact.") from None
                    artifact = staging / name
                    artifact.write_bytes(data)
                    restrict(artifact, 0o600)
                _record(staging / "result.json", remote)
                staging.rename(destination)
    return {"run": remote, "path": str(destination)}

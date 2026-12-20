"""Restricted OpenSSH transport for an explicitly enrolled Fluffle worker."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fluffle.config import ConfigError

_MAX_REQUEST_BYTES = 128 * 1024 * 1024
_MAX_RESPONSE_BYTES = 128 * 1024 * 1024
_DEFAULT_TIMEOUT = 300.0
_HOST_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\Z")
_USER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*\$?\Z")
_WORKER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_JSON_CHUNK_CHARS = 64 * 1024


@dataclass(frozen=True)
class SSHWorker:
    """Connection details for a worker enrolled with a dedicated host-key pin."""

    host: str
    user: str
    port: int
    identity_file: Path
    known_hosts_file: Path
    worker_id: str


def _validate(worker: SSHWorker, request: dict[str, Any], timeout: float) -> None:
    if not isinstance(worker, SSHWorker):
        raise ConfigError("Configure an SSHWorker before contacting a remote worker.")
    is_ipv6 = False
    if isinstance(worker.host, str) and ":" in worker.host:
        try:
            ipaddress.IPv6Address(worker.host)
            is_ipv6 = True
        except ipaddress.AddressValueError:
            pass
    if not is_ipv6 and (
        not isinstance(worker.host, str) or not _HOST_RE.fullmatch(worker.host) or worker.host.startswith("-")
    ):
        raise ConfigError("Set the worker host to a DNS name or IPv4 address without options or whitespace.")
    if not _USER_RE.fullmatch(worker.user):
        raise ConfigError("Set the worker SSH user to a valid account name.")
    if isinstance(worker.port, bool) or not isinstance(worker.port, int) or not 1 <= worker.port <= 65535:
        raise ConfigError("Set the worker SSH port to a number from 1 to 65535.")
    if not _WORKER_RE.fullmatch(worker.worker_id):
        raise ConfigError("Set the worker ID to 1-64 letters, numbers, dots, underscores, or hyphens.")
    if not isinstance(request, dict) or request.get("worker_id") != worker.worker_id:
        raise ConfigError("The request worker ID must match the enrolled worker ID.")
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 0 < timeout < float("inf"):
        raise ConfigError("Set the SSH request timeout to a positive finite number of seconds.")
    for field, label in ((worker.identity_file, "SSH identity"), (worker.known_hosts_file, "pinned known-hosts file")):
        if (
            not isinstance(field, Path)
            or not field.is_absolute()
            or any(token in str(field) for token in ("%", "${", "'", '"', "\n", "\r", "\t", " "))
        ):
            raise ConfigError(f"Set the {label} path to an absolute path without whitespace, quotes, or SSH expansion.")
        try:
            valid = field.is_file() and field.stat().st_size > 0
        except OSError:
            valid = False
        if not valid:
            raise ConfigError(f"The {label} file is missing or empty; configure it before contacting the worker.")


def _ssh_command(worker: SSHWorker, timeout: float) -> list[str]:
    connect_timeout = max(1, min(30, int(timeout)))
    return [
        "ssh",
        "-F",
        "none",
        "-T",
        "-p",
        str(worker.port),
        "-i",
        str(worker.identity_file),
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "IdentityAgent=none",
        "-o",
        "PasswordAuthentication=no",
        "-o",
        "KbdInteractiveAuthentication=no",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "ForwardAgent=no",
        "-o",
        "ForwardX11=no",
        "-o",
        "RequestTTY=no",
        "-o",
        "ProxyCommand=none",
        "-o",
        "ProxyJump=none",
        "-o",
        "CanonicalizeHostname=no",
        "-o",
        "GSSAPIAuthentication=no",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        f"UserKnownHostsFile={worker.known_hosts_file}",
        "-o",
        f"GlobalKnownHostsFile={os.devnull}",
        "-o",
        "UpdateHostKeys=no",
        "-o",
        f"ConnectTimeout={connect_timeout}",
        "--",
        f"{worker.user}@{worker.host}",
    ]


def _json_fragments(request: dict[str, Any]) -> tuple[str, ...]:
    """Freeze the JSON encoder output once without joining it into another large string."""
    encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return tuple(encoder.iterencode(request))


def _json_chunks(fragments: tuple[str, ...]):
    """Encode frozen JSON fragments in bounded pieces."""
    for fragment in fragments:
        for offset in range(0, len(fragment), _JSON_CHUNK_CHARS):
            yield fragment[offset : offset + _JSON_CHUNK_CHARS].encode("utf-8")


def call_worker(worker: SSHWorker, request: dict[str, Any], *, timeout: float = _DEFAULT_TIMEOUT) -> dict[str, Any]:
    """Send one bounded JSON request over SSH and verify the pinned worker identity.

    The server's administrator-installed forced command receives this JSON on stdin. The client
    never supplies a remote command, shell text, or SSH configuration from the environment.
    """
    _validate(worker, request, timeout)
    try:
        fragments = _json_fragments(request)
        encoded_size = sum(map(len, _json_chunks(fragments))) + 1
    except (TypeError, ValueError, UnicodeError) as exc:
        raise ConfigError(f"The worker request is not valid JSON: {exc}") from None
    if encoded_size > _MAX_REQUEST_BYTES:
        raise ConfigError("The worker request is too large to send over SSH.")
    try:
        process = subprocess.Popen(
            _ssh_command(worker, timeout),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C"},
        )
    except OSError as exc:
        raise ConfigError(f"Could not start OpenSSH for the worker: {exc}") from None

    output = bytearray()
    overflow = threading.Event()

    def read_stdout() -> None:
        assert process.stdout is not None
        while True:
            remaining = _MAX_RESPONSE_BYTES + 1 - len(output)
            chunk = process.stdout.read(min(65536, remaining))
            if not chunk:
                return
            output.extend(chunk)
            if len(output) > _MAX_RESPONSE_BYTES:
                overflow.set()
                process.kill()
                return

    def drain_stderr() -> None:
        assert process.stderr is not None
        while process.stderr.read(65536):
            pass

    def write_stdin() -> None:
        try:
            assert process.stdin is not None
            for chunk in _json_chunks(fragments):
                process.stdin.write(chunk)
            process.stdin.write(b"\n")
            process.stdin.close()
        except (BrokenPipeError, OSError):
            pass

    threads = [
        threading.Thread(target=read_stdout, daemon=True),
        threading.Thread(target=drain_stderr, daemon=True),
        threading.Thread(target=write_stdin, daemon=True),
    ]
    try:
        for thread in threads:
            thread.start()
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ConfigError(
            "The SSH worker did not respond before the deadline; check its availability and retry."
        ) from None
    finally:
        if process.returncode is None:
            process.kill()
            process.wait()
        for thread in threads:
            if thread.ident is not None:
                thread.join()
        process.stdin.close()
        process.stdout.close()
        process.stderr.close()
    if overflow.is_set():
        raise ConfigError("The SSH worker response exceeded the 128 MiB limit.")
    if process.returncode:
        raise ConfigError("The SSH worker connection failed; check its host-key pin, key access, and availability.")
    try:
        response = json.loads(output)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ConfigError("The SSH worker returned an invalid JSON response.") from None
    if not isinstance(response, dict):
        raise ConfigError("The SSH worker response must be a JSON object.")
    if response.get("worker_id") != worker.worker_id:
        raise ConfigError("The SSH endpoint returned a different worker ID; refusing its response.")
    return response

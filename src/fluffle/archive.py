"""Personal, checksummed archives of stable Fluffle review artifacts."""

from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
from collections.abc import Iterator
from pathlib import Path, PurePosixPath, PureWindowsPath

from fluffle.config import PROFILE_NAME, ConfigError
from fluffle.request_store import RequestStore
from fluffle.state import State, ensure_private_dir, file_lock, restrict

_VERSION = 1
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_REQUEST_FIELDS = {
    "id",
    "repository",
    "provider_origin",
    "base",
    "head",
    "local",
    "include_untracked",
    "patch_sha256",
    "pack_sha256",
    "created_at_utc",
    "branch",
    "shallow",
    "object_format",
    "github_account",
    "input_expired_at",
}
_RUN_FIELDS = {
    "id",
    "request_id",
    "provider",
    "profile",
    "status",
    "reason",
    "retry_of",
    "created_at_utc",
    "started_at_utc",
    "finished_at_utc",
    "exit_code",
    "result",
}


def _safe_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _no_symlink_ancestors(path: Path, *, include_leaf: bool = True) -> bool:
    parts = path.parents if not include_leaf else (path, *path.parents)
    return all(not item.is_symlink() for item in parts)


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino


def _remove_owned_tree(path: Path, identity: tuple[int, int] | None) -> None:
    if identity is not None and _identity(path) == identity:
        shutil.rmtree(path, ignore_errors=True)


def _beneath(root: Path, relative: str) -> Path:
    """Resolve an archive path and reject symlinks or paths escaping the archive root."""
    if not _relative_file(relative):
        raise ValueError("invalid archive path")
    target = root / relative
    resolved_root = root.resolve(strict=True)
    resolved_target = target.resolve(strict=True)
    if not resolved_target.is_relative_to(resolved_root):
        raise ValueError("archive path escapes its root")
    if not _no_symlink_ancestors(target):
        raise ValueError("archive path crosses a symlink")
    return target


def _indexed_reports(raw_index: bytes) -> Iterator[tuple[str | None, str]]:
    with io.StringIO(raw_index.decode("utf-8"), newline="") as stream:
        for row in csv.DictReader(stream):
            profile = row.get("profile") or ""
            # A historical index can contain an absolute path recorded on another OS.
            name = PureWindowsPath(row.get("output_path") or "").name
            if PROFILE_NAME.fullmatch(profile) and name.endswith(".txt") and _ID.fullmatch(PurePosixPath(name).stem):
                yield row.get("request_id"), f"data/{profile}/{name}"


def _archive_files(state: State, include_requests: bool) -> list[tuple[Path | bytes, str]]:
    selected: dict[str, Path | bytes] = {}
    has_index = _safe_file(state.runs_csv) and _no_symlink_ancestors(state.runs_csv)
    for folder, prefix, pattern in (
        (state.root / "logs", "logs", "*.log"),
        (state.data_dir / "evidence", "data/evidence", "*.json"),
    ):
        if folder.is_dir() and not folder.is_symlink():
            for source in folder.glob(pattern):
                if _safe_file(source) and _no_symlink_ancestors(source) and _ID.fullmatch(source.stem):
                    selected[f"{prefix}/{source.name}"] = source
    remote = state.root / "remote-runs"
    if remote.is_dir() and _no_symlink_ancestors(remote):
        for run_dir in remote.iterdir():
            if not _ID.fullmatch(run_dir.name) or run_dir.is_symlink() or not run_dir.is_dir():
                continue
            for filename in ("report.txt", "run.log", "evidence.json", "result.json"):
                source = run_dir / filename
                if _safe_file(source) and _no_symlink_ancestors(source):
                    selected[f"remote-runs/{run_dir.name}/{filename}"] = source
    if has_index:
        try:
            with file_lock(state.data_dir / ".runs.lock"):
                raw_index = state.runs_csv.read_bytes()
            selected["data/runs.csv"] = raw_index
            for _, relative in _indexed_reports(raw_index):
                source = state.root / relative
                if _safe_file(source) and _no_symlink_ancestors(source):
                    selected[relative] = source
        except (OSError, UnicodeError, csv.Error):
            raise ConfigError("could not read the run index for archive export") from None
    store = RequestStore(state, migrate=False)
    if store.records.is_dir() and _no_symlink_ancestors(store.records):
        for request_dir in store.records.iterdir():
            if request_dir.is_symlink() or not request_dir.is_dir() or not _ID.fullmatch(request_dir.name):
                continue
            metadata = request_dir / "request.json"
            attempts = request_dir / "runs.json"
            if not _safe_file(metadata) or not _safe_file(attempts):
                continue
            try:
                request = json.loads(metadata.read_text(encoding="utf-8"))
                if not isinstance(request, dict) or request.get("id") != request_dir.name:
                    continue
                safe_request = {key: value for key, value in request.items() if key in _REQUEST_FIELDS}
                source_runs = json.loads(attempts.read_text(encoding="utf-8"))
                if not isinstance(source_runs, list):
                    continue
                safe_runs = [
                    {key: value for key, value in row.items() if key in _RUN_FIELDS}
                    for row in source_runs
                    if isinstance(row, dict)
                ]
                selected[f"requests/{request_dir.name}/request.json"] = _json_source(safe_request)
                selected[f"requests/{request_dir.name}/runs.json"] = _json_source(safe_runs)
            except (OSError, UnicodeError, json.JSONDecodeError):
                continue
            if include_requests:
                for filename in ("objects.pack", "changes.patch"):
                    source = request_dir / filename
                    if _safe_file(source) and _no_symlink_ancestors(source):
                        selected[f"requests/{request_dir.name}/{filename}"] = source
    return [(selected[name], name) for name in sorted(selected)]


def _json_source(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True) + "\n").encode("utf-8")


def _file_record(path: Path) -> dict:
    with path.open("rb") as stream:
        return {"sha256": hashlib.file_digest(stream, "sha256").hexdigest(), "size": os.fstat(stream.fileno()).st_size}


def create_archive(
    state: State,
    destination: Path,
    *,
    include_requests: bool = False,
) -> Path:
    """Write an allowlisted filesystem snapshot. Request inputs are included only by explicit opt-in."""
    destination = Path(destination)
    if destination.exists() or destination.is_symlink():
        raise ConfigError("archive destination already exists; choose a new path")
    identity = None
    try:
        if not _no_symlink_ancestors(destination.parent):
            raise ValueError("archive destination path crosses a symlink")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.mkdir(mode=0o700)
        identity = _identity(destination)
        restrict(destination, 0o700)
        files: dict[str, dict[str, object]] = {}
        for source, relative in _archive_files(state, include_requests):
            target = destination / relative
            ensure_private_dir(target.parent)
            if isinstance(source, bytes):
                target.write_bytes(source)
            else:
                shutil.copyfile(source, target)
            restrict(target, 0o600)
            files[relative] = _file_record(target)
        manifest = {"format": "fluffle-archive", "version": _VERSION, "files": files}
        manifest_path = destination / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        restrict(manifest_path, 0o600)
        return destination
    except (OSError, ValueError) as exc:
        _remove_owned_tree(destination, identity)
        raise ConfigError(f"could not create archive: {exc}") from None


def _relative_file(value: object) -> bool:
    if not isinstance(value, str):
        return False
    path = PurePosixPath(value)
    return (
        not path.is_absolute()
        and ".." not in path.parts
        and bool(path.parts)
        and "\\" not in value
        and ":" not in value
    )


def verify_archive(path: Path) -> dict:
    """Validate manifest version, exact file inventory, regular-file types, sizes and digests."""
    root = Path(path)
    if root.is_symlink() or not root.is_dir() or not _no_symlink_ancestors(root):
        raise ConfigError("archive must be a directory; check the archive path")
    try:
        manifest_path = root / "manifest.json"
        if not _safe_file(manifest_path):
            raise ValueError("manifest must be a regular file")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if (
            not isinstance(manifest, dict)
            or manifest.get("format") != "fluffle-archive"
            or manifest.get("version") != _VERSION
        ):
            raise ValueError("unsupported archive format or version")
        files = manifest.get("files")
        if not isinstance(files, dict):
            raise ValueError("invalid file inventory")
        descendants = list(root.rglob("*"))
        if any(item.is_symlink() for item in descendants):
            raise ValueError("archive must not contain symlinks")
        actual = {p.relative_to(root).as_posix() for p in descendants if p.is_file()}
        if actual != set(files) | {"manifest.json"}:
            raise ValueError("archive file inventory does not match its manifest")
        for relative, record in files.items():
            if not _relative_file(relative) or relative == "manifest.json" or not isinstance(record, dict):
                raise ValueError("invalid archive path or entry")
            target = _beneath(root, relative)
            if record != _file_record(target):
                raise ValueError("archive checksum mismatch")
        return manifest
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError, TypeError) as exc:
        raise ConfigError(f"invalid archive: {exc}") from None


@contextlib.contextmanager
def _unlocked(path: Path, identity_file: Path) -> Iterator[Path]:
    """Decrypt an age archive to a temporary directory, rejecting unsafe tar members."""
    with tempfile.TemporaryDirectory(prefix="fluffle-age-") as temporary:
        private_root = Path(temporary).resolve()
        tar_path = private_root / "archive.tar"
        root = private_root / "snapshot"
        root.mkdir()
        try:
            subprocess.run(
                ["age", "--decrypt", "-i", str(identity_file), "-o", str(tar_path), str(path)],
                check=True,
                capture_output=True,
                timeout=300,
            )
            with tarfile.open(tar_path, "r:") as archive:
                members = archive.getmembers()
                if any(not member.isfile() or not _relative_file(member.name) for member in members):
                    raise ValueError("encrypted archive contains an unsafe entry")
                for member in members:
                    target = root / member.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    source = archive.extractfile(member)
                    with source, target.open("xb") as output:
                        shutil.copyfileobj(source, output)
                        output.flush()
                    restrict(target, 0o600)
            verify_archive(root)
            yield root
        except FileNotFoundError:
            raise ConfigError("age is required to read this encrypted archive; install age and retry") from None
        except (OSError, subprocess.SubprocessError, tarfile.TarError, ValueError) as exc:
            raise ConfigError(f"could not decrypt archive: {exc}") from None


def create_encrypted_archive(
    state: State,
    destination: Path,
    recipient_file: Path,
    *,
    include_requests: bool = False,
) -> Path:
    """Create an age encrypted tar snapshot using a recipient file (no key or passphrase in argv)."""
    destination = Path(destination)
    if destination.exists() or destination.is_symlink():
        raise ConfigError("archive destination already exists; choose a new path")
    try:
        with tempfile.TemporaryDirectory(prefix="fluffle-export-") as temporary:
            private_root = Path(temporary).resolve()
            snapshot = create_archive(state, private_root / "snapshot", include_requests=include_requests)
            tar_path = private_root / "archive.tar"
            with tarfile.open(tar_path, "w") as archive:
                for item in sorted(snapshot.rglob("*")):
                    if item.is_file():
                        archive.add(item, arcname=item.relative_to(snapshot).as_posix(), recursive=False)
            encrypted_path = private_root / "archive.age"
            subprocess.run(
                ["age", "-R", str(recipient_file), "-o", str(encrypted_path), str(tar_path)],
                check=True,
                capture_output=True,
                timeout=300,
            )
            if not _no_symlink_ancestors(destination.parent):
                raise ValueError("archive destination path crosses a symlink")
            destination.parent.mkdir(parents=True, exist_ok=True)
            with encrypted_path.open("rb") as source, destination.open("xb") as target:
                destination_identity = (os.fstat(target.fileno()).st_dev, os.fstat(target.fileno()).st_ino)
                shutil.copyfileobj(source, target)
            restrict(destination, 0o600)
        return destination
    except FileNotFoundError:
        raise ConfigError("age is required to create an encrypted archive; install age and retry") from None
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        if "destination_identity" in locals() and _identity(destination) == destination_identity:
            destination.unlink(missing_ok=True)
        raise ConfigError(f"could not create encrypted archive: {exc}") from None


def verify_encrypted_archive(path: Path, identity_file: Path) -> dict:
    """Decrypt and verify an age archive without retaining its plaintext snapshot."""
    with _unlocked(path, identity_file) as snapshot:
        return verify_archive(snapshot)


# Public spellings used by the CLI.
export_encrypted = create_encrypted_archive
verify_encrypted = verify_encrypted_archive


def copy_checkout(source: Path, destination: Path) -> Path:
    """Copy a recreated checkout into a new private directory without following its links."""
    source, destination = Path(source), Path(destination)
    if source.is_symlink() or not source.is_dir() or not _no_symlink_ancestors(source):
        raise ConfigError("recreated checkout must be a directory")
    if destination.exists() or destination.is_symlink():
        raise ConfigError("checkout destination already exists; choose a new path")
    identity = None
    try:
        if not _no_symlink_ancestors(destination.parent):
            raise ValueError("checkout destination path crosses a symlink")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.mkdir(mode=0o700)
        identity = _identity(destination)
        restrict(destination, 0o700)
        for item in source.rglob("*"):
            relative = item.relative_to(source)
            target = destination / relative
            if item.is_symlink():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(os.readlink(item), target_is_directory=item.is_dir())
            elif item.is_dir():
                ensure_private_dir(target)
            elif item.is_file():
                ensure_private_dir(target.parent)
                shutil.copyfile(item, target)
                restrict(target, 0o700 if item.stat().st_mode & stat.S_IXUSR else 0o600)
            else:
                raise ValueError(f"checkout contains a non-regular entry: {relative}")
        return destination
    except (OSError, ValueError) as exc:
        _remove_owned_tree(destination, identity)
        raise ConfigError(f"could not copy recreated checkout: {exc}") from None


@contextlib.contextmanager
def replay_request(path: Path, request_id: str) -> Iterator[Path]:
    """Validate an archive and materialize one saved request offline in a temporary state folder."""
    if not _ID.fullmatch(request_id):
        raise ConfigError("invalid request id")
    manifest = verify_archive(path)
    prefix = f"requests/{request_id}/"
    names = [name for name in manifest["files"] if name.startswith(prefix)]
    if not any(name == prefix + "request.json" for name in names):
        raise ConfigError(f"archive does not contain saved request: {request_id}")
    with tempfile.TemporaryDirectory(prefix="fluffle-archive-") as temporary:
        state = State(Path(temporary).resolve() / "state")
        records = state.data_dir / ".fluffle-requests" / "records" / request_id
        ensure_private_dir(records)
        for name in names:
            filename = name[len(prefix) :]
            if filename not in {"request.json", "runs.json", "objects.pack", "changes.patch"}:
                raise ConfigError("archive contains an unsupported request file")
            copied = records / filename
            shutil.copyfile(_beneath(Path(path), name), copied)
            if _file_record(copied) != manifest["files"][name]:
                raise ConfigError("archive changed during restore; verify it again before replaying")
        store = RequestStore(state, migrate=False)
        with store.materialize(request_id) as checkout:
            yield checkout


@contextlib.contextmanager
def replay_encrypted_request(path: Path, identity_file: Path, request_id: str) -> Iterator[Path]:
    """Decrypt, validate, then replay one request from an age archive without network access."""
    with _unlocked(path, identity_file) as snapshot:
        with replay_request(snapshot, request_id) as checkout:
            yield checkout


def _read_verified_artifact(path: Path, name: str, expected: dict) -> bytes:
    content = _beneath(path, name).read_bytes()
    if expected != {"sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}:
        raise ConfigError("Archive changed while opening the artifact. Verify it again.")
    return content


def read_artifact(path: Path, run_id: str, artifact: str) -> str:
    """Open one verified prior result without restoring mutable Fluffle state."""
    if not _ID.fullmatch(run_id):
        raise ConfigError("Choose a valid run ID from the archive.")
    files = verify_archive(path)["files"]
    remote_name = {"report": "report.txt", "log": "run.log", "evidence": "evidence.json"}[artifact]
    candidate = f"remote-runs/{run_id}/{remote_name}"
    if candidate in files:
        names = {candidate}
    elif artifact == "report":
        names = set()
        if "data/runs.csv" in files:
            raw_index = _read_verified_artifact(path, "data/runs.csv", files["data/runs.csv"])
            try:
                names = {
                    name for indexed_id, name in _indexed_reports(raw_index) if indexed_id == run_id and name in files
                }
            except (UnicodeError, csv.Error):
                raise ConfigError("Could not read the archived run index.") from None
    else:
        candidate = f"logs/{run_id}.log" if artifact == "log" else f"data/evidence/{run_id}.json"
        names = {candidate} & files.keys()
    if len(names) != 1:
        raise ConfigError(f"Archive has no unique {artifact} for this run ID.")
    name = names.pop()
    return _read_verified_artifact(path, name, files[name]).decode("utf-8", errors="replace")


def read_encrypted_artifact(path: Path, identity_file: Path, run_id: str, artifact: str) -> str:
    with _unlocked(path, identity_file) as snapshot:
        return read_artifact(snapshot, run_id, artifact)

"""`fluffle prune`: delete old review artifacts while keeping history readable.

History stays: run index rows, request records and attempt records are never deleted. Reports, evidence
and retained logs that are pruned are listed in ``data/.pruned.json`` so views can say so. A request whose
saved input is pruned records ``input_expired_at`` and refuses Retry and Add from then on.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import sys
import time
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path

from fluffle import archive, docker
from fluffle.config import ConfigError
from fluffle.grouped import terminal_cleanup_pending
from fluffle.request_store import RequestStore
from fluffle.state import REQUEST_ID_RE, State, file_lock, parse_utc_iso, utc_iso

DEFAULT_OLDER_THAN = "30d"
_DURATION = re.compile(r"^([1-9][0-9]{0,5})([hdw])$")
_UNIT_SECONDS = {"h": 3600, "d": 24 * 3600, "w": 7 * 24 * 3600}
ARTIFACTS = (
    "reports",
    "evidence",
    "logs",
    "launch logs",
    "saved inputs",
    "packs",
    "docker targets",
    "create fences",
)
_INPUT_FILES = ("objects.pack", "changes.patch")
_RUNNING_SUFFIXES = (".json", ".log", ".cancel", ".tmp")
# A pack being written holds its lock for minutes. Prune does not wait for it.
_PACK_LOCK_SECONDS = 0.5

NEWER = "newer than cutoff"
IN_USE = "in use"
UNFINISHED = "unfinished attempts"
NOT_ARCHIVED = "not in archive"
NOT_REGULAR = "not a regular file or folder"
UNREADABLE = "unreadable request"
FAILED = "could not remove"
NOT_CONFIRMED = "needs --remove-fences"


def parse_duration(text: str) -> int:
    """'12h', '30d' or '2w' as seconds."""
    match = _DURATION.fullmatch(text.strip().lower())
    if match is None:
        raise ConfigError("Give --older-than as a whole number and a unit: 12h, 30d or 2w.")
    return int(match[1]) * _UNIT_SECONDS[match[2]]


def archived_files(path: Path, identity_file: Path | None) -> dict[str, dict]:
    """Verify an archive and return its checksummed file inventory."""
    if identity_file is None:
        if not path.is_dir():
            raise ConfigError("Pass --identity-file to verify an encrypted archive before pruning saved inputs.")
        manifest = archive.verify_archive(path)
    else:
        manifest = archive.verify_encrypted(path, identity_file)
    return manifest["files"]


def _file_record(path: Path) -> dict:
    with path.open("rb") as stream:
        return {"sha256": hashlib.file_digest(stream, "sha256").hexdigest(), "size": os.fstat(stream.fileno()).st_size}


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except OSError:
        return None


def _is_regular(info: os.stat_result | None) -> bool:
    return info is not None and stat.S_ISREG(info.st_mode)


def _is_dir(info: os.stat_result | None) -> bool:
    return info is not None and stat.S_ISDIR(info.st_mode)


@dataclass
class Tally:
    found: int = 0
    removed: int = 0
    kept: Counter = field(default_factory=Counter)
    skipped: str | None = None


@dataclass
class Result:
    tallies: dict[str, Tally]
    dry_run: bool
    failures: int = 0


class Pruner:
    def __init__(
        self,
        state: State,
        *,
        older_than: int,
        dry_run: bool,
        archive_files: dict[str, dict] | None,
        docker_context: docker.DockerContext,
        remove_fences: bool = False,
        now: float | None = None,
    ) -> None:
        self.state = state
        self.now = time.time() if now is None else now
        self.cutoff = self.now - older_than
        self.stamp = utc_iso(self.now)
        self.dry_run = dry_run
        self.archive_files = archive_files
        self.context = docker_context
        self.remove_fences = remove_fences
        self.store = RequestStore(state)
        self.result = Result({name: Tally() for name in ARTIFACTS}, dry_run)
        self.pruned_runs: dict[str, list[str]] = {}

    # Paths: every folder from the state root down must be a real directory, so nothing is followed out of it.
    def _real_dir(self, path: Path) -> bool:
        current = self.state.root
        if not _is_dir(_lstat(current)):
            return False
        for part in path.relative_to(self.state.root).parts:
            current = current / part
            if not _is_dir(_lstat(current)):
                return False
        return True

    def _keep(self, tally: Tally, reason: str) -> None:
        tally.kept[reason] += 1

    def _failed(self, tally: Tally, path: Path | str, exc: Exception) -> None:
        name = path.name if isinstance(path, Path) else path
        print(f"warning: could not remove {name}: {exc}", file=sys.stderr)
        self._keep(tally, FAILED)
        self.result.failures += 1

    def run(self) -> Result:
        # Inputs are hashed before any lock is held, because a large pack can take a while to read.
        archived = self._archived_requests()
        try:
            with ExitStack() as locks:
                # The same order the review runner uses: transition first, then the request store lock.
                locks.enter_context(self.state.transition())
                if self._real_dir(self.store.root):
                    locks.enter_context(file_lock(self.store.lock))
                protected_runs, protected_requests, unreadable = self._activity()
                self._files("reports", self._report_files(), protected_runs, "report")
                evidence = self._listed(self.state.data_dir / "evidence", ".json")
                self._files("evidence", evidence, protected_runs, "evidence")
                self._files("logs", self._listed(self.state.logs_dir(), ".log"), protected_runs, "log")
                self._launch_logs(bool(protected_runs))
                self._inputs(protected_requests, unreadable, archived)
                self._targets(protected_requests, unreadable)
            self._packs()
            self._fences(protected_runs)
        finally:
            # Record what is already gone even when a later stage fails, so views still say "pruned".
            if self.pruned_runs and not self.dry_run:
                self.state.record_pruned(self.pruned_runs, self.stamp)
        return self.result

    def _launch_logs(self, active: bool) -> None:
        """Dashboard launch logs are named by launch, not by run, so none is removed while any review is active."""
        files = self._listed(self.state.root / "launches", ".log")
        if not active:
            self._files("launch logs", files, set(), None)
            return
        tally = self.result.tallies["launch logs"]
        for _path, _run_id in files:
            tally.found += 1
            self._keep(tally, IN_USE)

    def _activity(self) -> tuple[set[str], set[str], set[str]]:
        """Runs and requests prune must not touch, and request folders whose records cannot be read."""
        protected_runs: set[str] = set()
        running = self.state.running_dir()
        if self._real_dir(running):
            for path in running.iterdir():
                for suffix in _RUNNING_SUFFIXES:
                    if path.name.endswith(suffix):
                        protected_runs.add(path.name[: -len(suffix)])
        protected_requests: set[str] = set()
        unreadable: set[str] = set()
        if self._real_dir(self.store.records):
            unreadable = {path.name for path in self.store.records.iterdir() if path.name.startswith("req-")}
        for request in self.store.list(on_invalid=lambda _warning: None) if unreadable else []:
            request_id = request["id"]
            unreadable.discard(request_id)
            try:
                rows = self.store.runs(request_id)
                if not isinstance(rows, list) or not all(isinstance(row, dict) and "id" in row for row in rows):
                    raise ValueError("unexpected attempt records")
            except (OSError, ValueError):
                unreadable.add(request_id)
                continue
            if any(row.get("status") in {"pending", "running"} or terminal_cleanup_pending(row) for row in rows):
                protected_requests.add(request_id)
                protected_runs.update(row["id"] for row in rows)
        protected_requests |= self._unfetched_remote_requests()
        return protected_runs, protected_requests, unreadable

    def _unfetched_remote_requests(self) -> set[str]:
        """Requests with a remote worker attempt whose result is not fetched yet: a resend needs the saved input."""
        outbox = self.state.root / "worker-outbox"
        if not self._real_dir(outbox):
            return set()
        requests = set()
        for path in outbox.glob("*.json"):
            if _is_dir(_lstat(self.state.root / "remote-runs" / path.stem)):
                continue
            try:
                request_id = json.loads(path.read_text(encoding="utf-8")).get("request_id")
            except (OSError, ValueError, AttributeError):
                continue
            if isinstance(request_id, str):
                requests.add(request_id)
        return requests

    def _listed(self, folder: Path, suffix: str) -> list[tuple[Path, str]]:
        if not self._real_dir(folder):
            return []
        found = []
        for path in sorted(folder.iterdir()):
            run_id = path.name[: -len(suffix)]
            if path.name.endswith(suffix) and not run_id.startswith(".") and REQUEST_ID_RE.fullmatch(run_id):
                found.append((path, run_id))
        return found

    def _report_files(self) -> list[tuple[Path, str]]:
        if not self._real_dir(self.state.data_dir):
            return []
        found = []
        for folder in sorted(self.state.data_dir.iterdir()):
            if folder.name.startswith(".") or folder.name == "evidence" or not _is_dir(_lstat(folder)):
                continue
            found += self._listed(folder, ".txt")
        return found

    def _files(self, name: str, files: list[tuple[Path, str]], protected: set[str], artifact: str | None) -> None:
        tally = self.result.tallies[name]
        for path, run_id in files:
            tally.found += 1
            info = _lstat(path)
            if not _is_regular(info):
                self._keep(tally, NOT_REGULAR)
            elif run_id in protected:
                self._keep(tally, IN_USE)
            elif info.st_mtime >= self.cutoff:
                self._keep(tally, NEWER)
            else:
                try:
                    if not self.dry_run:
                        path.unlink()
                except OSError as exc:
                    self._failed(tally, path, exc)
                    continue
                tally.removed += 1
                if artifact is not None:
                    self.pruned_runs.setdefault(run_id, []).append(artifact)

    def _input_files(self, request_id: str) -> list[Path]:
        record = self.store.records / request_id
        return [record / name for name in _INPUT_FILES if _lstat(record / name) is not None]

    def _archived_requests(self) -> set[str]:
        """Requests whose saved input this archive holds byte for byte."""
        if self.archive_files is None or not self._real_dir(self.store.records):
            return set()
        archived = set()
        for record in self.store.records.iterdir():
            files = self._input_files(record.name) if _is_dir(_lstat(record)) else []
            if files and all(self._in_archive(record.name, path) for path in files):
                archived.add(record.name)
        return archived

    def _in_archive(self, request_id: str, path: Path) -> bool:
        files = self.archive_files or {}
        expected = files.get(f"requests/{request_id}/{path.name}")
        # Without the archived request record, the archived pack cannot be replayed.
        if expected is None or f"requests/{request_id}/request.json" not in files or not _is_regular(_lstat(path)):
            return False
        try:
            return _file_record(path) == expected
        except OSError:
            return False

    def _last_activity(self, request: dict) -> float:
        created = parse_utc_iso(request.get("created_at_utc"))
        moments = [created.timestamp() if created else self.now]
        info = _lstat(self.store.records / request["id"] / "runs.json")
        if info is not None:
            moments.append(info.st_mtime)
        return max(moments)

    def _inputs(self, protected: set[str], unreadable: set[str], archived: set[str]) -> None:
        tally = self.result.tallies["saved inputs"]
        if not self._real_dir(self.store.records):
            return
        by_id = {request["id"]: request for request in self.store.list(on_invalid=lambda _warning: None)}
        for record in sorted(self.store.records.iterdir()):
            request_id = record.name
            if not request_id.startswith("req-") or not _is_dir(_lstat(record)):
                continue
            request = by_id.get(request_id)
            # An expired request with input left over (an earlier removal failed) is tried again.
            if not self._input_files(request_id):
                continue
            tally.found += 1
            if request is None or request_id in unreadable:
                self._keep(tally, UNREADABLE)
            elif request_id in protected:
                self._keep(tally, UNFINISHED)
            elif request.get("input_expired_at") is None and self._last_activity(request) >= self.cutoff:
                self._keep(tally, NEWER)
            elif self.archive_files is not None and request_id not in archived:
                self._keep(tally, NOT_ARCHIVED)
            elif self.dry_run:
                tally.removed += 1
            else:
                try:
                    self.store.expire_input(request_id, self.stamp)
                except (OSError, ConfigError) as exc:
                    self._failed(tally, request_id, exc)
                    continue
                tally.removed += 1

    def _targets(self, protected: set[str], unreadable: set[str]) -> None:
        """Pinned Docker client folders. An attempt still needing Docker recovery keeps its request protected."""
        tally = self.result.tallies["docker targets"]
        root = self.state.root / "docker-targets"
        if not self._real_dir(root):
            return
        for request_dir in sorted(root.iterdir()):
            if not REQUEST_ID_RE.fullmatch(request_dir.name):
                continue
            if not _is_dir(_lstat(request_dir)):
                tally.found += 1
                self._keep(tally, NOT_REGULAR)
                continue
            for run_dir in sorted(request_dir.iterdir()):
                if not REQUEST_ID_RE.fullmatch(run_dir.name):
                    continue
                tally.found += 1
                info = _lstat(run_dir)
                if not _is_dir(info):
                    self._keep(tally, NOT_REGULAR)
                elif request_dir.name in unreadable:
                    self._keep(tally, UNREADABLE)
                elif request_dir.name in protected:
                    self._keep(tally, UNFINISHED)
                elif info.st_mtime >= self.cutoff:
                    self._keep(tally, NEWER)
                else:
                    try:
                        if not self.dry_run:
                            # rmtree removes links inside the folder and never follows them.
                            shutil.rmtree(run_dir)
                    except OSError as exc:
                        self._failed(tally, run_dir, exc)
                        continue
                    tally.removed += 1
            if not self.dry_run:
                try:
                    request_dir.rmdir()
                except OSError:
                    pass  # still holds a kept target

    def _packs(self) -> None:
        tally = self.result.tallies["packs"]
        cache = self.store.root / "packs"
        if not self._real_dir(cache):
            return
        for path in sorted(cache.glob("*.pack")):
            tally.found += 1
            info = _lstat(path)
            if not _is_regular(info):
                self._keep(tally, NOT_REGULAR)
            elif info.st_mtime >= self.cutoff:
                self._keep(tally, NEWER)
            elif self.dry_run:
                tally.removed += 1
            else:
                # Each saved request keeps its own copy, so a cache entry is safe to drop once no capture holds it.
                try:
                    with file_lock(cache / f"{path.stem}.lock", timeout=_PACK_LOCK_SECONDS):
                        # A capture may have replaced the entry while prune waited for the lock.
                        current = _lstat(path)
                        if not _is_regular(current) or current.st_mtime >= self.cutoff:
                            self._keep(tally, NEWER)
                            continue
                        path.unlink()
                except TimeoutError:
                    self._keep(tally, IN_USE)
                    continue
                except OSError as exc:
                    self._failed(tally, path, exc)
                    continue
                tally.removed += 1

    def _fences(self, protected_runs: set[str]) -> None:
        tally = self.result.tallies["create fences"]
        fences = docker.list_fence_containers(self.context)
        if fences is None:
            tally.skipped = "Docker context unreadable"
            return
        for fence in fences:
            tally.found += 1
            if fence.name.removeprefix("fluffle-") in protected_runs:
                self._keep(tally, UNFINISHED)
            elif fence.created >= self.cutoff:
                self._keep(tally, NEWER)
            elif not self.remove_fences:
                # A fence must stay until the daemon restarted or an administrator confirms the old create is gone.
                self._keep(tally, NOT_CONFIRMED)
            elif self.dry_run or docker.remove_fence_container(self.context, fence):
                tally.removed += 1
            else:
                self._failed(tally, fence.name, docker.DockerError("Docker did not confirm the removal"))


def prune(
    state: State,
    *,
    older_than: int,
    dry_run: bool = False,
    archive_files: dict[str, dict] | None = None,
    docker_context: docker.DockerContext = None,
    remove_fences: bool = False,
    now: float | None = None,
) -> Result:
    return Pruner(
        state,
        older_than=older_than,
        dry_run=dry_run,
        archive_files=archive_files,
        docker_context=docker_context,
        remove_fences=remove_fences,
        now=now,
    ).run()

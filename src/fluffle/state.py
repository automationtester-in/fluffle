"""Host-side state: per-profile credential homes, review output, the hourly ledger and the run index.

Layout under the state directory (default: ``~/.fluffle/state``):

    secrets/<profile>/home/   CodeRabbit login for one profile (never printed or logged)
    secrets/.api-keys/<pid>-<random>/api-key
                              a review API key, only while that review runs (mounted read-only)
    data/<profile>/.ledger    epoch-seconds stamp and reservation ID per review, written by the container
    data/<profile>/<id>.txt   plain-text output of one review
    data/runs.csv             run index: one row per container run
    data/evidence/<id>.json   structured review evidence for new runs
    data/.pruned.json         reports, evidence and logs removed by `fluffle prune`, by run ID
"""

from __future__ import annotations

import csv
import errno
import io
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

WINDOW_SECONDS = 3600
RUNS_HEADER = [
    "request_id",
    "started_at_utc",
    "finished_at_utc",
    "profile",
    "repository",
    "branch",
    "output_path",
    "exit_code",
    "result",
]
RUNNING_STALE_SECONDS = 6 * 3600
DASHBOARD_REQUEST_ID_ENV = "FLUFFLE_DASHBOARD_REQUEST_ID"
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


def utc_iso(epoch: float | None = None) -> str:
    moment = datetime.fromtimestamp(time.time() if epoch is None else epoch, UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_iso(value: str | None) -> datetime | None:
    try:
        return datetime.strptime(value or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def make_request_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{os.getpid()}-{secrets.token_hex(16)}"


def _windows_pid_alive(pid: int) -> bool:  # pragma: no cover - Win32 process handles are Windows only
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL

    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER (PID absent)
    try:
        return kernel.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0 (process exited)
    finally:
        kernel.CloseHandle(handle)


def _windows_process_started(pid: int) -> str | None:  # pragma: no cover - Win32 process handles are Windows only
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    times = [wintypes.FILETIME() for _ in range(4)]
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
            return None
        created = times[0]
        return str((created.dwHighDateTime << 32) | created.dwLowDateTime)
    finally:
        kernel.CloseHandle(handle)


def _linux_stat_fields(pid: int, proc: Path) -> list[str] | None:
    try:
        stat = (proc / str(pid) / "stat").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    # The command name may contain spaces and parentheses, so fields start after the last ')'.
    fields = stat.rpartition(")")[2].split()
    return fields or None


def _linux_process_started(pid: int, proc: Path) -> str | None:
    """Boot ID plus start ticks since boot: unlike wall-clock start times, a clock change cannot alter it."""
    try:
        boot = (proc / "sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return None
    fields = _linux_stat_fields(pid, proc)
    if fields is None or fields[0] in {"Z", "X", "x"}:
        return None
    return f"{boot}:{fields[19]}" if len(fields) > 19 else None


def process_started(pid: int, proc: Path = Path("/proc")) -> str | None:
    """A marker of when this process started, so a reused PID is not mistaken for it. None when unknown."""
    if os.name == "nt":  # pragma: no cover - Win32 process handles are Windows only
        return _windows_process_started(pid)
    if (proc / "self" / "stat").exists():
        return _linux_process_started(pid, proc)
    try:
        proc = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env={**os.environ, "LC_ALL": "C", "TZ": "UTC0"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    started = proc.stdout.strip()
    return started if proc.returncode == 0 and started else None


def pid_alive(pid: int, proc: Path = Path("/proc")) -> bool:
    """True when a process with this ID exists or its liveness cannot be determined."""
    if os.name == "nt":  # pragma: no cover - Win32 process handles are Windows only
        return _windows_pid_alive(pid)
    if os.name != "posix":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if (proc / "self" / "stat").exists():
        fields = _linux_stat_fields(pid, proc)
        if fields and fields[0] in {"Z", "X", "x"}:
            return False
    return True


def restrict(path: Path, mode: int) -> None:
    """Apply owner-only permissions. Windows has no POSIX mode bits, so this is a no-op there."""
    if os.name == "posix" and path.exists():
        os.chmod(path, mode)


def ensure_private_dir(path: Path) -> Path:
    """Create a state directory with 0700 permissions, including any missing parent.

    ``Path.mkdir(mode=...)`` applies its mode to the last component only, and the umask can still
    clear bits, so a permissive umask could leave the state root or an intermediate folder
    readable by others. Directories that already exist are restricted too.
    """
    path = Path(path)
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)
    restrict(path, 0o700)
    return path


def _lock_file_descriptor(fd: int) -> None:
    if os.name == "nt":  # pragma: no cover - Windows locks use a byte range
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _open_without_links(path: str, flags: int) -> int:
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


def open_regular(path: Path) -> BinaryIO:
    """Open a file that a review's container could have written. Anything but a regular file counts as missing.

    A container can write its profile's report folder, so a link there must not reach another file on the host.
    It also replaces the ledger there at the start of a review, so look again when the file is not the one just seen.
    """
    missing = FileNotFoundError(errno.ENOENT, "not a regular file", str(path))
    for _attempt in range(10):
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            break
        try:
            stream = open(path, "rb", opener=_open_without_links)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):  # it turned into a link after lstat
                raise missing from exc
            raise
        opened = os.fstat(stream.fileno())
        if stat.S_ISREG(opened.st_mode) and os.path.samestat(before, opened):
            return stream
        stream.close()
    raise missing


@contextmanager
def file_lock(path: Path, timeout: float = 10.0) -> Iterator[None]:
    """Hold an exclusive OS lock on a stable file until its descriptor closes."""
    deadline = time.monotonic() + timeout
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        while True:
            try:
                _lock_file_descriptor(fd)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"timed out waiting for lock {path.name}. Another process still holds it, and the system "
                        "frees it when that process ends. Do not delete the file."
                    ) from None
                time.sleep(0.1)
        yield
    finally:
        os.close(fd)


# A key folder older than this whose review process is gone was left by a hard kill.
STALE_API_KEY_SECONDS = 60 * 60


def _interrupt_on_term(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


# How long a finished review's live log is kept for the dashboard: seven days.
RETAINED_LOG_SECONDS = 7 * 24 * 60 * 60


def _remove_quietly(path: Path) -> None:
    """Delete a file that is no longer needed. A failure is reported and never stops the caller."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        print(f"warning: could not remove {path.name}: {exc}", file=sys.stderr)


# An open quote in a damaged run index makes everything after it one value, which can be longer than the default limit.
csv.field_size_limit(2**31 - 1)


def _ends_in_open_quote(index: str) -> bool:
    """True when the CSV reader would take the next line as part of a quoted value."""
    rows = csv.reader(io.StringIO(f"{index}\r\nnext", newline=""))
    return deque(rows, maxlen=1).pop() != ["next"]


class State:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.data_dir = self.root / "data"
        self.secrets_dir = self.root / "secrets"
        self.runs_csv = self.data_dir / "runs.csv"

    def auth_home(self, profile: str) -> Path:
        return self.secrets_dir / profile / "home"

    @property
    def api_keys_dir(self) -> Path:
        # Profile names cannot start with a dot, so this never collides with a profile's folder.
        return self.secrets_dir / ".api-keys"

    @contextmanager
    def api_key_file(self, key: str) -> Iterator[Path]:
        """Hold ``key`` in a 0600 file in a new 0700 folder beside the profile credentials, then remove it.

        The credentials area is already mounted into review containers, so any Docker setup that can
        mount a profile's login can mount the key. The folder is removed on success, failure, Ctrl+C,
        and (in the main thread) SIGTERM, which is raised as KeyboardInterrupt so the review stops its
        container and records the interruption. A hard kill leaves it for ``sweep_api_keys``.
        """
        ensure_private_dir(self.api_keys_dir)
        folder = self.api_keys_dir / f"{os.getpid()}-{secrets.token_hex(16)}"
        folder.mkdir(mode=0o700)
        restrict(folder, 0o700)
        handler_installed = False
        previous: object = None
        try:
            if threading.current_thread() is threading.main_thread():
                previous = signal.signal(signal.SIGTERM, _interrupt_on_term)
                handler_installed = True
            path = folder / "api-key"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(key + "\n")
            yield path
        finally:
            if handler_installed:
                signal.signal(signal.SIGTERM, previous)  # type: ignore[arg-type]
            shutil.rmtree(folder, ignore_errors=True)

    def sweep_api_keys(self, max_age: float = STALE_API_KEY_SECONDS) -> None:
        """Remove key folders left by a review that was killed before it could clean up.

        A folder is removed only when it is older than ``max_age`` and its review process is gone,
        so a long --wait review keeps its key.
        """
        try:
            entries = list(self.api_keys_dir.iterdir())
        except OSError:
            return
        cutoff = time.time() - max_age
        for entry in entries:
            owner, _, _ = entry.name.partition("-")
            try:
                if entry.lstat().st_mtime > cutoff or (owner.isdigit() and pid_alive(int(owner))):
                    continue
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
            except OSError as exc:
                print(f"warning: could not remove a leftover API key folder: {exc}", file=sys.stderr)

    def review_dir(self, profile: str) -> Path:
        return self.data_dir / profile

    def provider_limit_path(self, profile: str) -> Path:
        return self.review_dir(profile) / ".coderabbit-limit.json"

    def record_provider_limit(self, profile: str, reset_at: float | None, included: int | None) -> None:
        """Remember CodeRabbit's own plan limit and when it resets, as CodeRabbit last reported them."""
        path = self.provider_limit_path(profile)
        # A review's container can write this folder. A new file cannot be a link it left to another file.
        tmp = path.with_suffix(f".{secrets.token_hex(8)}.tmp")
        try:
            ensure_private_dir(path.parent)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump({"reset_at": reset_at, "included": included, "seen_at": time.time()}, stream)
            os.replace(tmp, path)
        except OSError as exc:
            _remove_quietly(tmp)
            print(f"warning: could not save CodeRabbit's limit for {profile}: {exc}", file=sys.stderr)

    def provider_limit(self, profile: str) -> dict | None:
        try:
            with open_regular(self.provider_limit_path(profile)) as stream:
                value = json.load(stream)
        except (OSError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def ensure_profile(self, profile: str) -> None:
        """Create the profile's directories with owner-only permissions."""
        for directory in (
            self.root,
            self.secrets_dir,
            self.secrets_dir / profile,
            self.auth_home(profile),
            self.data_dir,
            self.review_dir(profile),
        ):
            ensure_private_dir(directory)

    def review_account_path(self, profile: str, run_id: str) -> Path:
        return self.review_dir(profile) / f".{run_id}.account"

    def clear_review_account(self, profile: str, run_id: str) -> None:
        _remove_quietly(self.review_account_path(profile, run_id))

    def ledger_stamps(self, profile: str) -> list[int]:
        try:
            with open_regular(self.review_dir(profile) / ".ledger") as stream:
                text = stream.read().decode("utf-8")
        except FileNotFoundError:
            return []
        stamps = []
        for line in text.splitlines():
            fields = line.split()
            if fields:
                try:
                    stamps.append(int(fields[0]))
                except ValueError:
                    continue
        return sorted(stamps)

    def window_stamps(self, profile: str, now: float | None = None) -> list[int]:
        now = time.time() if now is None else now
        cutoff = now - WINDOW_SECONDS
        return [stamp for stamp in self.ledger_stamps(profile) if stamp > cutoff]

    def next_slot(self, profile: str, limit: int, now: float | None = None) -> int | None:
        """Epoch second when the next review slot opens, or None if a slot is free now."""
        window = self.window_stamps(profile, now)
        if len(window) < limit:
            return None
        # Drop the (len - limit)-th oldest stamp to get back under the limit.
        return window[len(window) - limit] + WINDOW_SECONDS

    def read_runs(self, last: int | None = None) -> list[dict[str, str]]:
        """Read the run index, optionally retaining only its newest ``last`` rows."""
        if not self.runs_csv.exists():
            return []
        # A line cut short by a full disk has missing fields and can end inside a character. Show what it holds.
        with self.runs_csv.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            rows = csv.DictReader(fh, restval="")
            if last is None:
                return list(rows)
            return list(deque(rows, maxlen=min(last, sys.maxsize)))

    def find_run(self, request_id: str) -> dict[str, str] | None:
        """Return the first matching row in chronological order without loading the index."""
        try:
            with self.runs_csv.open("r", encoding="utf-8", errors="replace", newline="") as fh:
                for row in csv.DictReader(fh, restval=""):
                    if row.get("request_id") == request_id:
                        return row
        except FileNotFoundError:
            return None
        return None

    def append_run(self, row: dict[str, str]) -> None:
        ensure_private_dir(self.data_dir)
        with file_lock(self.data_dir / ".runs.lock"):
            with self.runs_csv.open("a", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=RUNS_HEADER)
                header = (",".join(RUNS_HEADER) + "\r\n").encode()
                saved = self.runs_csv.read_bytes()
                if saved != header and header.startswith(saved):  # a new index, or one whose header was cut short
                    fh.truncate(0)
                    writer.writeheader()
                # End a line that a full disk cut short, or this run would become part of it. An open quote
                # can also be further up, where an earlier version added runs after it.
                elif _ends_in_open_quote(saved.decode("utf-8", errors="replace")):
                    fh.write('"\r\n')
                elif not saved.endswith(b"\n"):
                    fh.write("\r\n")
                writer.writerow({key: row.get(key, "") for key in RUNS_HEADER})
            restrict(self.runs_csv, 0o600)

    def write_evidence(self, request_id: str, evidence: dict) -> None:
        path = self.data_dir / "evidence" / f"{request_id}.json"
        tmp = path.with_suffix(".tmp")
        try:
            ensure_private_dir(path.parent)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(evidence, stream)
            os.replace(tmp, path)
        except OSError as exc:
            _remove_quietly(tmp)
            print(f"warning: could not save review evidence for {request_id}: {exc}", file=sys.stderr)

    def read_evidence(self, request_id: str) -> dict | None:
        if not REQUEST_ID_RE.fullmatch(request_id):
            return None
        path = self.data_dir / "evidence" / f"{request_id}.json"
        try:
            evidence = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return evidence if isinstance(evidence, dict) else None

    def pruned_path(self) -> Path:
        return self.data_dir / ".pruned.json"

    def pruned_runs(self) -> dict[str, dict[str, str]]:
        """Run ID to {artifact: UTC time} for reports, evidence and logs that `fluffle prune` removed."""
        try:
            value = json.loads(self.pruned_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(value, dict):
            return {}
        return {key: item for key, item in value.items() if isinstance(item, dict)}

    def record_pruned(self, removed: dict[str, list[str]], stamp: str) -> None:
        """Remember which artifacts were pruned, so history can say so instead of showing nothing."""
        ensure_private_dir(self.data_dir)
        with file_lock(self.data_dir / ".runs.lock"):
            current = self.pruned_runs()
            for run_id, artifacts in removed.items():
                current.setdefault(run_id, {}).update(dict.fromkeys(artifacts, stamp))
            path = self.pruned_path()
            tmp = path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(current, stream, sort_keys=True)
            os.replace(tmp, path)

    # Live state: one small JSON file per review in progress, written by the host runner.
    # Entries whose process has exited are removed on read, so a crash never shows as "running".
    def running_dir(self) -> Path:
        return self.root / "running"

    def mark_running(self, request_id: str, info: dict) -> None:
        directory = ensure_private_dir(self.running_dir())
        target = directory / f"{request_id}.json"
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps({**info, "request_id": request_id}), encoding="utf-8")
        restrict(tmp, 0o600)
        os.replace(tmp, target)

    def running_log(self, request_id: str) -> Path:
        return self.running_dir() / f"{request_id}.log"

    def running_info(self, request_id: str) -> dict | None:
        """The live entry for one review, or None if it is not in progress."""
        try:
            info = json.loads((self.running_dir() / f"{request_id}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return info if isinstance(info, dict) else None

    def logs_dir(self) -> Path:
        """Output of finished reviews, kept for a while so the dashboard can read the last bytes."""
        return self.root / "logs"

    def retained_log(self, request_id: str) -> Path:
        return self.logs_dir() / f"{request_id}.log"

    def read_retained_log(self, request_id: str) -> str | None:
        """Read only the expected regular file, even if logs/ or the log is a symlink."""
        path = self.retained_log(request_id)
        try:
            resolved = path.resolve(strict=True)
            if resolved != self.root.resolve() / "logs" / path.name or not resolved.is_file():
                return None
            return resolved.read_text(encoding="utf-8", errors="replace")
        except (OSError, RuntimeError):
            return None  # The log may have been pruned.

    def cancel_marker(self, request_id: str) -> Path:
        return self.running_dir() / f"{request_id}.cancel"

    @contextmanager
    def transition(self) -> Iterator[None]:
        """Serialise a queued review's start with a Stop request, so one of them always wins.

        The runner holds this while it checks for a cancel and marks the review running. A Stop
        takes it too, through stop_queued, so a cancel is either seen before the start or refused
        because the review has already started.
        """
        ensure_private_dir(self.running_dir())
        with file_lock(self.running_dir() / ".transition.lock"):
            yield

    def stop_queued(self, request_id: str) -> bool:
        """Cancel a review only while it is still queued. False once it has started (or ended)."""
        with self.transition():
            info = self.running_info(request_id)
            if info is None or info.get("status") != "waiting":
                return False
            self.request_cancel(request_id)
            return True

    def request_cancel(self, request_id: str) -> None:
        """Ask a queued review to stop. The waiting runner checks for this and cleans up itself.

        A file is used instead of a signal: on Windows a signal ends the process without its cleanup.
        """
        ensure_private_dir(self.running_dir())
        self.cancel_marker(request_id).touch()

    def cancel_requested(self, request_id: str) -> bool:
        return self.cancel_marker(request_id).exists()

    def clear_running(self, request_id: str) -> None:
        """Remove a review's live entry. Its log is kept under logs/ and pruned after RETAINED_LOG_SECONDS.

        Keeping the log is best effort. Report failures without raising them because
        the caller still has to record the review's history row.
        """
        _remove_quietly(self.running_dir() / f"{request_id}.json")
        _remove_quietly(self.cancel_marker(request_id))
        try:
            if self.running_log(request_id).is_file():
                self._keep_log(request_id)
        except OSError as exc:
            print(f"warning: could not keep the output of {request_id}: {exc}", file=sys.stderr)

    def _keep_log(self, request_id: str) -> None:
        ensure_private_dir(self.logs_dir())
        self.running_log(request_id).replace(self.retained_log(request_id))
        cutoff = time.time() - RETAINED_LOG_SECONDS
        for path in self.logs_dir().glob("*.log"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
            except FileNotFoundError:
                continue  # another review finishing at the same moment pruned it first

    def list_running(self, now: float | None = None, *, prune_dead: bool = True) -> list[dict]:
        now = time.time() if now is None else now
        found: list[dict] = []
        if not self.running_dir().is_dir():
            return found
        for path in self.running_dir().glob("*.json"):
            try:
                info = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            pid = info.get("pid")
            if isinstance(pid, int) and not pid_alive(pid):
                if prune_dead:
                    try:
                        path.unlink()
                    except OSError:
                        pass
                continue
            started = parse_utc_iso(info.get("started_at_utc"))
            if started is None:
                continue
            last_seen = parse_utc_iso(info.get("heartbeat_at_utc")) or started
            if now - last_seen.timestamp() > RUNNING_STALE_SECONDS:
                continue
            info["started_epoch"] = started.timestamp()
            found.append(info)
        return sorted(found, key=lambda item: item["started_epoch"])

    def report_file(self, relative: str | None, *, data_root: Path | None = None) -> Path | None:
        """Resolve a report path recorded in runs.csv, refusing anything outside data/."""
        if not relative:
            return None
        try:
            candidate = (self.root / relative).resolve()
            candidate.relative_to(data_root if data_root is not None else self.data_dir.resolve())
            metadata = candidate.stat()
        except (OSError, RuntimeError, ValueError):
            return None
        return candidate if stat.S_ISREG(metadata.st_mode) else None

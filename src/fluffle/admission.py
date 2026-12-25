"""Cross-process admission control for resource-intensive reviews."""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from urllib.parse import unquote

from . import docker
from .state import ensure_private_dir, file_lock, pid_alive, process_started

POLL_SECONDS = 0.25
PROBE_TIMEOUT_SECONDS = 2.0
_LOOK_AGAIN_POLLS = 20  # look at the holders of the slots again about every five seconds


def host_resources() -> dict[str, float | int | None]:
    """Return host CPU busy percent and available memory in MiB when measurable."""
    cpu: float | None = None
    available: int | None = None
    if sys.platform.startswith("linux"):
        try:

            def sample() -> tuple[int, int]:
                fields = Path("/proc/stat").read_text().splitlines()[0].split()[1:]
                values = [int(value) for value in fields]
                # Guest time is already included in user/nice; summing it again
                # inflates total CPU time on virtualized hosts.
                total = sum(values[:8])
                return total, values[3] + (values[4] if len(values) > 4 else 0)

            total_a, idle_a = sample()
            time.sleep(0.05)
            total_b, idle_b = sample()
            total_delta = total_b - total_a
            if total_delta > 0:
                cpu = 100.0 * (1 - (idle_b - idle_a) / total_delta)
            for line in Path("/proc/meminfo").read_text().splitlines():
                if line.startswith("MemAvailable:"):
                    available = int(line.split()[1]) // 1024
                    break
        except (OSError, ValueError, IndexError):
            pass
    elif sys.platform == "darwin":
        try:
            output = subprocess.run(
                ["top", "-l", "2", "-n", "0"], capture_output=True, text=True, check=True, timeout=PROBE_TIMEOUT_SECONDS
            ).stdout
            matches = re.findall(r"(\d+(?:\.\d+)?)% idle", output)
            if matches:
                cpu = 100.0 - float(matches[-1])
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
        try:
            output = subprocess.run(
                ["vm_stat"], capture_output=True, text=True, check=True, timeout=PROBE_TIMEOUT_SECONDS
            ).stdout
            page_size = re.search(r"page size of (\d+) bytes", output)
            free = re.search(r"Pages free:\s+(\d+)", output)
            inactive = re.search(r"Pages inactive:\s+(\d+)", output)
            speculative = re.search(r"Pages speculative:\s+(\d+)", output)
            if page_size and free and inactive and speculative:
                pages = sum(int(match.group(1)) for match in (free, inactive, speculative))
                available = pages * int(page_size.group(1)) // (1024 * 1024)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return {"cpu_percent": cpu, "available_mb": available}


def _wait_reason(cpu: float | None, memory: int | None, max_cpu: int, min_free_mb: int) -> str:
    reasons: list[str] = []
    if cpu is not None and cpu >= max_cpu:
        reasons.append("host CPU")
    if memory is not None and memory < min_free_mb:
        reasons.append("available memory")
    return " and ".join(reasons) if reasons else "parallel review limit"


def _slot_owner(root: Path, index: int) -> int | None:
    """The Fluffle process that holds a taken slot, by its own record, or None when it cannot be recognized."""
    try:
        record = (root / f"admission-{index}.owner").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    pid, _, started = record.partition("\n")
    if not re.fullmatch(r"[1-9][0-9]{0,9}", pid) or not pid_alive(int(pid)):
        return None
    # When the system cannot tell the start time, then or now, the process ID alone has to do.
    return int(pid) if not started or process_started(int(pid)) in (None, started) else None


def _unrecognized_advice(root: Path, slots: set[int]) -> str:
    locks = " and ".join(str(root / f"admission-{index}.lock") for index in sorted(slots))
    return (
        f" A process that Fluffle does not recognize holds {locks}. Fluffle never removes such a lock. The system "
        "frees it when that process ends, so find the process (on macOS and Linux with `lsof FILE`) instead of "
        "deleting the file."
    )


@contextmanager
def admit(
    root: Path,
    max_parallel: int,
    max_cpu: int,
    min_free_mb: int,
    cancellation: Event | None = None,
) -> Iterator[Path | None]:
    """Yield a locked slot's scanner marker path, or None on cancellation."""
    ensure_private_dir(root)
    announced: set[str] = set()
    full_polls = 0  # how often every slot was taken
    suspects: set[int] = set()  # slots whose holder was not recognized at the last look
    me = f"{os.getpid()}\n{process_started(os.getpid()) or ''}"
    owner = root  # set with every slot taken below
    entered = None
    held = None

    def release() -> None:
        # The record goes first: once the lock is free, the file belongs to the next holder.
        with contextlib.suppress(OSError):
            owner.unlink(missing_ok=True)
        held.__exit__(None, None, None)

    try:
        while True:
            if cancellation is not None and cancellation.is_set():
                break
            key = reason = "parallel review limit"
            advice = ""
            busy = 0
            for index in range(max_parallel):
                if cancellation is not None and cancellation.is_set():
                    break
                candidate = file_lock(root / f"admission-{index}.lock", timeout=0)
                try:
                    candidate.__enter__()
                except TimeoutError:
                    busy += 1
                    continue
                held = candidate
                owner = root / f"admission-{index}.owner"
                with contextlib.suppress(OSError):  # the record only explains a wait; the lock is what counts
                    owner.write_text(me, encoding="utf-8")
                marker = root / f"admission-{index}.scanner"
                if marker.exists():
                    # A record without a socket means the standard one.
                    name, _, host = marker.read_text(encoding="ascii").partition("\n")
                    host = unquote(host) or docker.DEFAULT_SCANNER_HOST
                    if not docker.remove_scanner(name, host):
                        key = reason = f"scanner cleanup on the Docker daemon at {host}"
                        release()
                        held = None
                        continue
                    marker.unlink()
                break
            if cancellation is not None and cancellation.is_set():
                break
            if held is not None:
                resources = host_resources()
                if cancellation is not None and cancellation.is_set():
                    break
                cpu = resources["cpu_percent"]
                memory = resources["available_mb"]
                cpu_ok = cpu is None or cpu < max_cpu
                memory_ok = memory is None or memory >= min_free_mb
                if cpu_ok and memory_ok:
                    entered = marker
                    break
                release()
                held = None
                key = reason = _wait_reason(cpu, memory, max_cpu, min_free_mb)
            elif busy == max_parallel:
                key = ""
                if full_polls == 1 or full_polls % _LOOK_AGAIN_POLLS == 0:
                    owners = [_slot_owner(root, index) for index in range(max_parallel)]
                    unrecognized = {index for index, pid in enumerate(owners) if pid is None}
                    # A new holder writes its record just after it takes the lock, so one look is not enough.
                    lasting, suspects = unrecognized & suspects, unrecognized
                    if known := ", ".join(str(pid) for pid in dict.fromkeys(owners) if pid is not None):
                        reason += f" (in use by Fluffle process {known})"
                    if lasting:
                        key, advice = "unrecognized lock", _unrecognized_advice(root, lasting)
                    elif full_polls or not unrecognized:
                        key = "parallel review limit"
                full_polls += 1
            # Name each limiting resource once: a wait can start on memory and go on because of the CPU.
            if key and key not in announced:
                print(f"Waiting for {reason} before starting review...{advice}", file=sys.stderr, flush=True)
                announced.add(key)
            if cancellation is not None:
                cancellation.wait(POLL_SECONDS)
            else:
                time.sleep(POLL_SECONDS)
        yield entered
    finally:
        if held is not None:
            with contextlib.suppress(OSError):
                release()

"""Cross-process admission control for resource-intensive reviews."""

from __future__ import annotations

import contextlib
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
from .state import ensure_private_dir, file_lock

POLL_SECONDS = 0.25
PROBE_TIMEOUT_SECONDS = 2.0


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
    announced = False
    entered = None
    held = None
    try:
        while True:
            if cancellation is not None and cancellation.is_set():
                break
            reason = "parallel review limit"
            for index in range(max_parallel):
                if cancellation is not None and cancellation.is_set():
                    break
                candidate = file_lock(root / f"admission-{index}.lock", timeout=0)
                try:
                    candidate.__enter__()
                except TimeoutError:
                    continue
                held = candidate
                marker = root / f"admission-{index}.scanner"
                if marker.exists():
                    # A record without a socket means the standard one.
                    name, _, host = marker.read_text(encoding="ascii").partition("\n")
                    host = unquote(host) or docker.DEFAULT_SCANNER_HOST
                    if not docker.remove_scanner(name, host):
                        reason = f"scanner cleanup on the Docker daemon at {host}"
                        held.__exit__(None, None, None)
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
                held.__exit__(None, None, None)
                held = None
                reason = _wait_reason(cpu, memory, max_cpu, min_free_mb)
            if not announced:
                print(f"Waiting for {reason} before starting review...", file=sys.stderr, flush=True)
                announced = True
            if cancellation is not None:
                cancellation.wait(POLL_SECONDS)
            else:
                time.sleep(POLL_SECONDS)
        yield entered
    finally:
        if held is not None:
            with contextlib.suppress(OSError):
                held.__exit__(None, None, None)

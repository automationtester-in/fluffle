"""Run several reviews at once, with separate limits for batch concurrency and hourly usage."""

from __future__ import annotations

import os
import shlex
import threading
from collections import defaultdict, deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from fluffle.config import ConfigError
from fluffle.review import EXIT_FAIL, EXIT_INTERRUPTED, reject_inline_api_key

RUNNER_FLAGS = {"--dry-run", "--preflight", "--wait", "--profile", "--max-files", "--jobs", "--api-key-file"}


@dataclass(frozen=True)
class Job:
    repo: str
    profile_override: str | None
    review_args: tuple[str, ...]


def parse_jobs(text: str) -> list[Job]:
    """One job per line: ``<repo-path> [--profile NAME] [review options...]``. '#' starts a comment."""
    jobs: list[Job] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            lexer = shlex.shlex(line, posix=True)
            lexer.whitespace_split = True
            lexer.commenters = ""
            if os.name == "nt":
                # Keep native path separators while still recognizing quoted arguments.
                lexer.escape = ""
            tokens = list(lexer)
        except ValueError as exc:
            raise ConfigError(f"jobs line {lineno}: {exc}") from None
        repo, rest = tokens[0], tokens[1:]
        profile = None
        if rest[:1] == ["--profile"]:
            if len(rest) < 2:
                raise ConfigError(f"jobs line {lineno}: --profile needs a name")
            profile, rest = rest[1], rest[2:]
        # A key written into a jobs file would sit on disk next to the job list; take it from the batch command.
        reject_inline_api_key(rest, f"jobs line {lineno}: ")
        for token in rest:
            flag = token.partition("=")[0]
            if flag in RUNNER_FLAGS:
                raise ConfigError(
                    f"jobs line {lineno}: {flag} is a Fluffle option. "
                    "Use --profile directly after the repository, and --jobs, --wait, or --api-key-file "
                    "on the batch command. "
                    "For other Fluffle options, use fluffle review."
                )
        jobs.append(Job(repo=repo, profile_override=profile, review_args=tuple(rest)))
    return jobs


def run_batch(
    jobs: Sequence[Job],
    *,
    profile_of: Callable[[Job], str],
    limit_of: Callable[[str], int],
    run_one: Callable[[Job], int],
    max_workers: int,
    cancellation: threading.Event | None = None,
) -> list[tuple[Job, int]]:
    """Run every job, with at most ``limit_of(profile)`` running for each profile and ``max_workers`` overall."""
    cancel = cancellation if cancellation is not None else threading.Event()
    pending: dict[str, deque[int]] = defaultdict(deque)
    for index, job in enumerate(jobs):
        pending[profile_of(job)].append(index)

    slots = {name: min(len(queue), max(1, limit_of(name))) for name, queue in pending.items()}
    workers = min(max_workers, sum(slots.values()))
    ready = deque(pending)
    lock = threading.Lock()
    codes = [EXIT_INTERRUPTED] * len(jobs)

    def worker() -> None:
        while True:
            with lock:
                # Every eligible profile appears once. If all queues are empty or
                # saturated, the remaining workers can handle all future work.
                if cancel.is_set() or not ready:
                    return
                name = ready.popleft()
                index = pending[name].popleft()
                slots[name] -= 1
                if slots[name] and pending[name]:
                    ready.append(name)

            try:
                codes[index] = run_one(jobs[index])
            except Exception:
                codes[index] = EXIT_FAIL
            finally:
                with lock:
                    if not slots[name] and pending[name]:
                        ready.append(name)
                    slots[name] += 1

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        try:
            futures = [pool.submit(worker) for _ in range(workers)]
            for future in futures:
                future.result()
        except KeyboardInterrupt:
            cancel.set()
    return list(zip(jobs, codes, strict=True))

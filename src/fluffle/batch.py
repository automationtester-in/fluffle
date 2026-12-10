"""Run several reviews at once.

Each profile may run up to its hourly allowance concurrently. The hourly count itself is enforced
atomically inside each container (flock on the profile's ledger), so concurrent starts cannot
exceed the limit. This module only bounds how many jobs are launched at the same time.
"""

from __future__ import annotations

import os
import shlex
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from fluffle.config import ConfigError
from fluffle.review import EXIT_INTERRUPTED

RUNNER_FLAGS = {"--dry-run", "--preflight", "--wait", "--profile", "--max-files", "--jobs"}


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
        for token in rest:
            flag = token.partition("=")[0]
            if flag in RUNNER_FLAGS:
                raise ConfigError(
                    f"jobs line {lineno}: {flag} is a Fluffle option. "
                    "Use --profile directly after the repository and --jobs or --wait on the batch command. "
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
    gates: dict[str, threading.BoundedSemaphore] = {}
    for job in jobs:
        name = profile_of(job)
        gates.setdefault(name, threading.BoundedSemaphore(max(1, limit_of(name))))

    def task(job: Job) -> tuple[Job, int]:
        with gates[profile_of(job)]:
            return job, EXIT_INTERRUPTED if cancel.is_set() else run_one(job)

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = []
        try:
            for job in jobs:
                futures.append(pool.submit(task, job))
            return [future.result() for future in futures]
        except KeyboardInterrupt:
            cancel.set()
            return [future.result() for future in futures] + [(job, EXIT_INTERRUPTED) for job in jobs[len(futures) :]]

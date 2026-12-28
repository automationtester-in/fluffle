"""Trusted machine policy and one bounded set of offline checks per review."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import tomllib
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from statistics import median
from threading import Event, Lock

from fluffle import admission, docker, scanners
from fluffle.config import ConfigError
from fluffle.gitenv import git_checkout_environment, git_path, harden, quoted_git_path, unquoted_git_path
from fluffle.state import State, ensure_private_dir, file_lock

_LIMITS = {
    "max_parallel": (1, 16),
    "max_cpu": (1, 100),
    "min_free_mb": (0, 1048576),
    "cpus": (1, 32),
    "memory_mb": (128, 65536),
    "timeout": (1, 3600),
}
PATCH_REVIEWERS = {"pr-agent", "aider"}
SNAPSHOTS_SUPPORTED = hasattr(os, "O_NOFOLLOW")  # Windows cannot copy a checkout without following links
_MAX_BYTES = 128 * 1024 * 1024


@dataclass(frozen=True)
class Policy:
    images: dict[str, str] = field(default_factory=dict)
    max_parallel: int = 2
    max_cpu: int = 90
    min_free_mb: int = 768
    cpus: int = 1
    memory_mb: int = 1024
    timeout: int = 180
    database_dates: dict[str, date] = field(default_factory=dict)

    def slot(self, state: State, cancel: Event | None):
        return admission.admit(state.root / "admission", self.max_parallel, self.max_cpu, self.min_free_mb, cancel)

    def describe(self) -> str:
        checks = ", ".join(self.images) or "none"
        return (
            f"Offline checks: {checks}. Up to {self.max_parallel} reviewer{'s' if self.max_parallel != 1 else ''}. "
            f"Wait at {self.max_cpu}% host CPU or below {self.min_free_mb} MiB available RAM. "
            f"Each check: {self.cpus} CPU, {self.memory_mb} MiB, {self.timeout}s limit."
        )


def load(state: State) -> Policy | None:
    path = state.root / "reviewers.toml"
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
        images = raw.pop("images", {})
        if not isinstance(images, dict) or any(
            name not in (*scanners.NAMES, *PATCH_REVIEWERS)
            or not isinstance(image, str)
            or not re.fullmatch("sha256:[0-9a-f]{64}", image)
            for name, image in images.items()
        ):
            raise ValueError
        dates = raw.pop("database_dates", {})
        if not isinstance(dates, dict) or any(
            name not in {"trivy", "osv-scanner"} or type(day) is not date for name, day in dates.items()
        ):
            raise ValueError
        for key, value in raw.items():
            if key not in _LIMITS or type(value) is not int or not _LIMITS[key][0] <= value <= _LIMITS[key][1]:
                raise ValueError
        return Policy(images=images, database_dates=dates, **raw)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise ConfigError(f"Cannot load {path}. Check limits and pinned scanner image IDs in reviewers.toml.") from None


def overview(state: State) -> str:
    try:
        policy = load(state)
    except ConfigError as error:
        return str(error)
    return (
        policy.describe()
        if policy
        else "CodeRabbit only. Configure offline checks and resource limits in reviewers.toml."
    )


def summary(state: State) -> str:
    """One short line for the onboarding table."""
    try:
        policy = load(state)
    except ConfigError as error:
        return str(error)
    return policy.describe() if policy else "CodeRabbit only (add offline checks in reviewers.toml)"


def onboarding(state: State) -> str:
    info = overview(state)
    runs = state.read_runs(last=1)
    evidence = state.read_evidence(runs[-1].get("request_id", "")) if runs else None
    last = (evidence or {}).get(
        "usage_summary"
    ) or "No measurements yet. Time, CPU, RAM, tokens and cost appear after review."
    return f"{info} Last run: {last}"


@contextmanager
def scan_folder(state: State):
    """A private folder for one set of checks, in the state folder because Docker already shares it.

    A Mac's Docker often cannot read the system temporary folder. The system does not empty this one, so
    each use first removes what a killed Fluffle process left behind. The owner holds a lock on its folder,
    which the system releases when the process ends. A process ID could be reused by another process.
    """
    root = ensure_private_dir(state.root / "scans")
    with ExitStack() as stack:
        # One process at a time, so nobody removes a new folder before its owner has locked it.
        with file_lock(root / ".lock"):
            for entry in root.glob("scan-*"):
                # The lock is refused while the owner works, or the folder vanishes as the owner removes it.
                with suppress(OSError):
                    with file_lock(entry / ".lock", timeout=0):
                        pass
                    # Release the lock first, because Windows cannot delete an open file.
                    shutil.rmtree(entry, ignore_errors=True)
            # Another process can sweep this folder while it is being removed. The next use removes any rest.
            folder = tempfile.TemporaryDirectory(prefix="scan-", dir=root, ignore_cleanup_errors=True)
            path = Path(stack.enter_context(folder)).resolve()
            stack.enter_context(file_lock(path / ".lock", timeout=0))
        yield path


def snapshot(repo: Path, dest: Path, include_untracked: bool, omitted: list[str] | None = None) -> list[str]:
    """Copy regular working files only. Never follow symlinks in any component."""
    names = (
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "core.fsmonitor=false",
                "ls-files",
                "-z",
                "--cached",
                *(["--others", "--exclude-standard"] if include_untracked else []),
            ],
            check=True,
            capture_output=True,
            timeout=30,
            env=git_checkout_environment(),
        )
        .stdout.decode()
        .split("\0")
    )
    if len(names) > 10001 or not SNAPSHOTS_SUPPORTED:
        raise ValueError("Unsupported snapshot")
    # The outer TemporaryDirectory stays private. Allow the container UID to
    # traverse the bind mount even with a restrictive host umask.
    dest.chmod(0o755)
    files = []
    remaining = _MAX_BYTES
    for name in sorted(set(names) - {""}):
        parts = name.split("/")
        if any(p in {".git", "", "..", "."} for p in parts) or "\\" in name or not name.isprintable():
            raise ValueError("Unsafe file name")
        with ExitStack() as stack:
            parent = os.open(repo, os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, parent)
            try:
                for part in parts[:-1]:
                    parent = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                    stack.callback(os.close, parent)
                if not stat.S_ISREG(os.stat(parts[-1], dir_fd=parent, follow_symlinks=False).st_mode):
                    if omitted is not None:
                        omitted.append(name)
                    continue
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            except FileNotFoundError:
                continue
            with os.fdopen(fd, "rb") as stream:
                content = stream.read(remaining + 1)
            remaining -= len(content)
            if remaining < 0:
                raise ValueError("Snapshot too large")
            target = dest / name
            directory = dest
            for part in parts[:-1]:
                directory /= part
                directory.mkdir(exist_ok=True)
                directory.chmod(0o755)
            target.write_bytes(content)
            target.chmod(0o444)
            files.append(name)
    return files


def frozen_diff(
    repo: Path,
    dest: Path,
    base: str | None,
    *,
    committed_head: str | None = None,
    omitted: list[str] | None = None,
    staged: bool = False,
) -> bytes:
    """Use an isolated Git index, without the source repository's hooks or filter commands.

    `staged` takes the whole change from the checkout's own index, as a restored request holds it. The copied files
    in `dest` have no links and no file modes.
    """
    if not base or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base):
        raise ValueError("A resolved base commit is required")
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env = harden({**env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})

    def git(cwd, *args, stdin=None):
        return subprocess.run(
            ["git", *args], cwd=cwd, env=env, input=stdin, capture_output=True, check=True, timeout=30
        ).stdout

    clean = dict(env)
    objects = quoted_git_path(git_path(repo, "objects", clean))
    with tempfile.TemporaryDirectory() as directory:
        git(directory, "init", "--bare", "--template=", "--object-format=" + ("sha1" if len(base) == 40 else "sha256"))
        env.update(GIT_DIR=directory, GIT_WORK_TREE=str(dest), GIT_ALTERNATE_OBJECT_DIRECTORIES=objects)
        if staged:
            shutil.copyfile(git_path(repo, "index", clean), Path(directory) / "index")
        elif committed_head is not None:
            if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", committed_head):
                raise ValueError("A resolved head commit is required")
            git(dest, "read-tree", committed_head)
        else:
            git(dest, "read-tree", base)
            git(dest, "-c", "core.fileMode=false", "add", "--all", "--force", "--", ".")
            if omitted:
                # Restore skipped links and submodules without expanding names as pathspecs.
                git(
                    dest,
                    "--literal-pathspecs",
                    "reset",
                    "--quiet",
                    base,
                    "--pathspec-from-file=-",
                    "--pathspec-file-nul",
                    stdin=b"".join(name.encode() + b"\0" for name in omitted),
                )
        patch = git(
            dest,
            "-c",
            "core.quotePath=false",
            "diff",
            "--cached",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            base,
            "--",
        )
    if len(patch) > 2 * 1024 * 1024 or b"Binary files " in patch:
        raise ValueError("Unsupported patch")
    return patch


def agent_result(rc: int, output: str, patch: bytes) -> dict:
    result = json.loads(output)
    coverage = result["coverage"]
    issues = result["review"]["key_issues_to_review"]
    if (
        rc
        or not isinstance(result.get("usage"), dict)
        or not isinstance(issues, list)
        or len(issues) > 100
        or type(coverage["total_chunks"]) is not int
        or coverage["total_chunks"] < 1
        or type(coverage["failed_chunks"]) is not int
        or not 0 <= coverage["failed_chunks"] <= coverage["total_chunks"]
        or not isinstance(coverage["files_not_reviewed"], list)
        or not isinstance(coverage["files_partially_reviewed"], list)
    ):
        raise ValueError("No valid review")
    partial = bool(coverage["failed_chunks"] or coverage["files_not_reviewed"] or coverage["files_partially_reviewed"])
    findings = []
    for issue in issues:
        # PR-Agent asks its model for a YAML block, so a path normally ends with one line end.
        path = issue["relevant_file"]
        if not isinstance(path, str):
            raise ValueError("Invalid finding")
        path = path.removesuffix("\n")
        row = scanners.finding(path, issue["start_line"], "pr-agent")
        if not row or row["path"] != path:
            raise ValueError("Invalid finding")
        findings.append(row)
    _check_added_lines(findings, patch)
    return {
        "status": "partial" if partial else "findings" if issues else "clean",
        "count": len(issues),
        "findings": findings,
        "tokens": metrics({}, result, 0, {})["usage"]["tokens"],
        "omitted_files": len(coverage["files_not_reviewed"]),
        "partial_files": len(coverage["files_partially_reviewed"]),
    }


def aider_result(rc: int, output: str, patch: bytes) -> dict:
    """Keep only locations on added lines of the supplied Git diff."""
    data = json.loads(output)
    if rc or not isinstance(data, dict) or set(data) != {"findings"}:
        raise ValueError("Invalid Aider report")
    issues = data["findings"]
    if not isinstance(issues, list) or len(issues) > 100:
        raise ValueError("Invalid Aider findings")
    findings = []
    for issue in issues:
        if not isinstance(issue, dict) or set(issue) != {"path", "line"}:
            raise ValueError("Invalid Aider finding")
        row = scanners.finding(issue["path"], issue["line"], "aider")
        if not row or row["path"] != issue["path"]:
            raise ValueError("Invalid Aider location")
        findings.append(row)

    _check_added_lines(findings, patch)
    return {"status": "findings" if findings else "clean", "count": len(findings), "findings": findings}


def _check_added_lines(findings: list[dict], patch: bytes) -> None:
    """Treat model locations as untrusted, even when the report has a valid schema."""
    pending = {(row["path"], row["line"]) for row in findings}
    path = None
    line = None
    for raw in patch.split(b"\n"):
        if raw.startswith(b"diff --git "):
            path = line = None
        elif line is None and raw.startswith(b"+++ "):
            # Git still quotes some names with core.quotePath=false, such as one with a double quote.
            path = unquoted_git_path(raw[4:].removesuffix(b"\t")).removeprefix("b/")
        elif match := re.match(rb"@@ -[0-9]+(?:,[0-9]+)? \+([0-9]+)(?:,[0-9]+)? @@", raw):
            line = int(match[1])
        elif line is not None and raw.startswith((b"+", b" ")):
            if raw.startswith(b"+"):
                pending.discard((path, line))
            line += 1
    if pending:
        raise ValueError("Finding outside added lines")


class StopSignal:
    """Combine grouped cancellation with a stop marker written by another process."""

    def __init__(self, state: State, request_id: str, event: Event | None):
        self.state = state
        self.request_id = request_id
        self.event = event or Event()

    def is_set(self):
        return self.event.is_set() or self.state.cancel_requested(self.request_id)

    def wait(self, seconds):
        return self.event.wait(seconds)


_CONTROLS = {
    ".gitleaks.toml",
    ".gitleaksignore",
    ".semgrepignore",
    ".opengrepignore",
    "trivy.yaml",
    "trivy-secret.yaml",
    "osv-scanner.toml",
    ".bandit",
    ".ignore",
}


class CheckSet:
    """Share completed results across profiles dispatched together for a frozen request."""

    def __init__(self):
        self.lock = Lock()
        self.results: dict[str, dict] = {}
        self.plan = None

    @contextmanager
    def _wait_for_checks(self, cancel: Event | None):
        # One profile may be waiting for host capacity indefinitely. Other
        # profiles must still be able to stop without cancelling that profile.
        while cancel is None or not cancel.is_set():
            if self.lock.acquire(timeout=admission.POLL_SECONDS):
                try:
                    yield cancel is None or not cancel.is_set()
                finally:
                    self.lock.release()
                return
        yield False

    def run(
        self,
        policy: Policy,
        state: State,
        repo: Path,
        cancel: Event | None,
        include_untracked: bool,
        base: str | None = None,
        *,
        committed_head: str | None = None,
        staged: bool = False,
        docker_host: str = docker.DEFAULT_SCANNER_HOST,
        unchanged: Callable[[], bool] = lambda: True,
    ) -> dict:
        if not policy.images:
            return {}
        with self._wait_for_checks(cancel) as acquired:
            if not acquired:
                return {name: {"status": "cancelled"} for name in policy.images}
            if self.plan != policy:
                self.results = {}
                self.plan = policy
            results = {name: {**row, "reused": True} for name, row in self.results.items()}
            if len(results) == len(policy.images):
                return results
            with ExitStack() as stack:
                omitted = []
                reason = "scan folder unavailable"
                try:
                    dest = stack.enter_context(scan_folder(state)) / "source"
                    dest.mkdir()
                    # Waiting for another profile's checks can outlast the caller's look at the Git metadata.
                    reason = "checkout changed"
                    if not unchanged():
                        raise ValueError(reason)
                    reason = "snapshot unavailable"
                    files = snapshot(repo, dest, include_untracked, omitted)
                except (OSError, ValueError, subprocess.SubprocessError):
                    return {name: results.get(name, {"status": "failed", "reason": reason}) for name in policy.images}
                # Capture the model input before excluding local scanner configuration.
                patch = None
                if PATCH_REVIEWERS.intersection(policy.images).difference(results):
                    try:
                        patch = frozen_diff(
                            repo, dest, base, committed_head=committed_head, omitted=omitted, staged=staged
                        )
                    except (OSError, ValueError, subprocess.SubprocessError):
                        pass
                for file in files:
                    if Path(file).name.lower() in _CONTROLS:
                        (dest / file).unlink()
                files = [file for file in files if Path(file).name.lower() not in _CONTROLS]
                for name, image in policy.images.items():
                    if name in results:
                        continue
                    mount = dest
                    extra = {}
                    if name in PATCH_REVIEWERS:
                        try:
                            if patch is None:
                                raise ValueError
                            mount = dest.parent / name
                            mount.mkdir()
                            mount.chmod(0o755)
                            (mount / "change.diff").write_bytes(patch)
                            (mount / "change.diff").chmod(0o444)
                        except (OSError, ValueError, subprocess.SubprocessError):
                            results[name] = {
                                "status": "failed",
                                "reason": "cannot capture review diff, check base and size",
                            }
                            continue
                        extra["patch_sha256"] = hashlib.sha256(patch).hexdigest()
                        args = ["/opt/fluffle/review"] if patch else None
                    else:
                        args = scanners.arguments(name, files)
                    if not args:
                        reason = "no patch to review" if name in PATCH_REVIEWERS else "no matching files"
                        results[name] = {"status": "skipped", "reason": reason}
                        continue
                    with policy.slot(state, cancel) as ready:
                        if not ready:
                            results[name] = {"status": "cancelled"}
                            continue
                        start = time.monotonic()
                        try:
                            rc, output, stats = docker.run_check(
                                image,
                                mount,
                                args,
                                cpus=policy.cpus,
                                memory_mb=policy.memory_mb,
                                timeout=policy.timeout,
                                cancellation=cancel,
                                marker=ready,
                                host=docker_host,
                            )
                            if rc == 130 and cancel is not None and cancel.is_set():
                                row = {"status": "cancelled"}
                            else:
                                if name == "aider":
                                    row = aider_result(rc, output, patch)
                                elif name == "pr-agent":
                                    row = agent_result(rc, output, patch)
                                else:
                                    row = scanners.parse(name, rc, output)
                                if stats.get("output_truncated"):
                                    row["status"] = "partial"
                            row.update(stats, exit_code=rc)
                        except docker.CleanupPendingError:
                            row = {"status": "failed", "reason": "scanner cleanup pending"}
                        except (
                            docker.DockerError,
                            OSError,
                            ValueError,
                            RecursionError,
                            KeyError,
                            TypeError,
                            AttributeError,
                        ):
                            row = {"status": "failed", "reason": "check unavailable"}
                        if name in {"trivy", "osv-scanner"}:
                            day = policy.database_dates.get(name)
                            row["database_date"] = str(day) if day else None
                            if not day or not 0 <= (datetime.now(UTC).date() - day).days <= 7:
                                row["reason"] = "database date unknown, stale or invalid"
                                if row["status"] in {"clean", "findings"}:
                                    row["status"] = "partial"
                        results[name] = {
                            **row,
                            **extra,
                            "image": image,
                            "duration_seconds": round(time.monotonic() - start, 3),
                        }
            self.results = {
                name: row for name, row in results.items() if row["status"] in {"clean", "findings", "skipped"}
            }
            return {name: results[name] for name in policy.images}


def estimate(state: State, repository: str, profile: str, group: str) -> str | None:
    """Summarize independent successful runs. Missing measurements never stand for zero."""
    samples = {"duration_seconds": [], "cpu_percent": [], "peak_memory_mb": [], "cost_usd": []}
    seen = set()
    try:
        for run in reversed(state.read_runs(last=200)):
            rid = run.get("request_id", "")
            if not rid or rid in seen:
                continue
            seen.add(rid)  # Only the newest row can own the evidence currently stored for this ID.
            if (run.get("repository"), run.get("profile"), run.get("result")) != (repository, profile, "success"):
                continue
            record = state.read_evidence(rid)
            if not record or record.get("estimate_group") != group:
                continue
            usage = record.get("usage")
            if not isinstance(usage, dict):
                continue
            for key, values in samples.items():
                value = record.get(key) if key == "duration_seconds" else usage.get(key)
                if type(value) in (int, float) and 0 <= value < math.inf:
                    values.append(float(value))
    except (OSError, ValueError, OverflowError, RecursionError, csv.Error):
        return None

    def describe(key: str, unit: str) -> str:
        values = samples[key]
        if len(values) < 5:
            return "unknown"
        # Three digits are enough, but from 1000 on they would print as 1.54e+03.
        middle, low, high = (
            f"{value:.0f}" if value >= 100 else f"{value:.3g}" for value in (median(values), min(values), max(values))
        )
        return f"{middle}{unit} ({low}–{high}, n={len(values)})"

    if len(samples["duration_seconds"]) < 5:
        return None
    return (
        f"Estimate from similar reviews, median (range, sample size) · time {describe('duration_seconds', 's')} "
        f"· CodeRabbit CPU {describe('cpu_percent', '%')} · peak RAM {describe('peak_memory_mb', ' MiB')} "
        f"· cost {describe('cost_usd', ' USD')}"
    )


def metrics(stats: dict, completion: dict, seconds: float, checks: dict) -> dict:
    usage = completion.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    tokens = usage.get("totalTokens", usage.get("total_tokens"))
    cost = usage.get("costUsd")
    # Larger numbers are no measurements, and some cannot be printed as a decimal.
    if type(tokens) is not int or not 0 <= tokens < 2**63:
        tokens = None
    if type(cost) not in (float, int) or not 0 <= cost < 2**63:
        cost = None
    values = {"cpu_percent": None, "peak_memory_mb": None, **stats, "tokens": tokens, "cost_usd": cost}

    def show(key, unit):
        return "unknown" if values[key] is None else f"{values[key]:g}{unit}"

    summary = (
        f"Review {seconds:g}s · CodeRabbit CPU {show('cpu_percent', '%')} · peak RAM {show('peak_memory_mb', ' MiB')} "
        f"· tokens {show('tokens', '')} · cost {show('cost_usd', ' USD')}"
    )
    for name, row in checks.items():
        if row["status"] != "skipped":
            summary += f" · {name} {row['status']}"
            if row.get("count"):
                summary += f" ({row['count']})"
            if row.get("reused"):
                summary += " (reused)"
            elif "duration_seconds" in row:
                summary += f" {row['duration_seconds']:g}s"
                if row.get("cpu_percent") is not None:
                    summary += f" CPU {row['cpu_percent']:g}%"
                if row.get("peak_memory_mb") is not None:
                    summary += f" RAM {row['peak_memory_mb']:g} MiB"
            if row.get("tokens") is not None:
                summary += f" {row['tokens']} tokens"
    return {"usage": values, "checks": checks, "usage_summary": summary}

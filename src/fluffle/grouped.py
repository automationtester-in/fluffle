"""Coordinate durable, grouped CodeRabbit reviews."""

from __future__ import annotations

import os
import secrets
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path
from typing import TypedDict

from fluffle import docker, onboard, policy
from fluffle.config import Config, ConfigError, contained_path, resolve_path
from fluffle.request_store import RequestStore
from fluffle.review import (
    EXIT_INTERRUPTED,
    EXIT_OK,
    EXIT_QUOTA,
    EXIT_RATE_LIMITED,
    Selection,
    admit_metadata,
    aggregate_exit_codes,
    local_agent_policy,
    metadata_problem,
    run_pr_agent_attempt,
    run_review,
    stop_running,
)
from fluffle.state import State, pid_alive, process_started, utc_iso

_RESULT_STATUSES = {
    "success": "complete",
    "reused": "complete",
    "skipped": "skipped",
    "interrupted": "stopped",
    "failure": "failure",
    "incomplete": "failure",
    "blocked": "failure",
    "rate_limited": "refused",
}
_WORKER_EXITED = "Review worker exited. Retry the attempt."
_CLEANUP_PENDING = "Docker could not confirm container cleanup. Fluffle will check again before allowing Retry."


class StopResult(TypedDict):
    stop_requested: bool
    docker_confirmed: bool | None
    status: str


def attempt_owner(run: dict) -> int | None:
    field = {"running": "worker_pid", "pending": "launch_pid"}.get(run["status"])
    pid = run.get(field)
    return pid if type(pid) is int and pid > 0 else None


def abandoned_run(run: dict) -> bool:
    pid = attempt_owner(run)
    if pid is None:
        return False
    if not pid_alive(pid):
        return True
    # A live PID may belong to a new process that reused the dead owner's ID.
    recorded = run.get("worker_started" if run["status"] == "running" else "launch_started")
    if not recorded:
        return False
    current = process_started(pid)
    return current is not None and current != recorded


def is_local(run: dict) -> bool:
    """True for an attempt of an offline reviewer. It has no account and no container named after the attempt."""
    return run.get("provider", "coderabbit") != "coderabbit"


def terminal_cleanup_pending(run: dict) -> bool:
    return (
        run.get("status") in {"complete", "skipped", "failure", "stopped", "refused"}
        and run.get("docker_cleanup_confirmed") is not True
        and ("execution_claim" in run or "worker_pid" in run)
    )


def recovery_history(state: State) -> dict[str, dict]:
    """Index the newest recognized runner outcome for each attempt."""
    return {row["request_id"]: row for row in state.read_runs() if row.get("result") in _RESULT_STATUSES}


def attempt_outcome(result: str, evidence: dict) -> str:
    """Map a recorded runner result to an attempt status, requiring CodeRabbit's completion evidence."""
    completion = evidence.get("completion_status")
    if result == "skipped":
        return "skipped" if completion == "review_skipped" else "failure"
    if result in {"success", "reused"}:
        return "complete" if completion in {"review_completed", "review_skipped"} else "failure"
    return _RESULT_STATUSES[result]


def attempt_reason(result: str, evidence: dict) -> str:
    """Describe invalid completion evidence without presenting the runner result as the failure cause."""
    if result in {"success", "reused", "skipped"} and attempt_outcome(result, evidence) == "failure":
        return "Review runner did not provide valid completion evidence."
    if evidence.get("provider") == "pr-agent" and result in {"failure", "incomplete"}:
        return evidence.get("checks", {}).get("pr-agent", {}).get("reason") or result
    return result


def recovered_run(state: State, history: dict[str, dict], run: dict, reason: str = _WORKER_EXITED) -> tuple[str, str]:
    row = history.get(run["id"])
    if row is None:
        pending_exit = run.get("pending_exit_code")
        if pending_exit == EXIT_INTERRUPTED:
            return "stopped", "stopped by user"
        if pending_exit == EXIT_QUOTA:
            return "refused", "hourly allowance is full"
        if pending_exit == EXIT_RATE_LIMITED:
            return "refused", "CodeRabbit's own review limit is reached"
        return "failure", reason
    result = row["result"]
    if result != "interrupted" and row.get("exit_code") == str(EXIT_QUOTA):
        return "refused", "hourly allowance is full"
    evidence = state.read_evidence(run["id"]) or {}
    return attempt_outcome(result, evidence), attempt_reason(result, evidence)


def remove_attempt_container(run: dict, context: str | None) -> bool:
    """Remove an attempt's container on the daemon it started on, or report that cleanup is unconfirmed."""
    if run.get("docker_cleanup_confirmed") is True:
        return True
    if is_local(run):
        # Its scanner is recorded with the admission slot, and the next holder of that slot removes it.
        return True
    if "execution_claim" not in run and "worker_pid" not in run:
        # Cancelled before any worker claimed it, so it never reached Docker.
        return True
    target = docker.target_from_run(run) or run.get("docker_context", context)
    host = run.get("docker_host")
    name = f"fluffle-{run['id']}"
    if run.get("docker_create_inflight") is True:
        if run.get("docker_create_supervised") is not True:
            return False
        create_pid = run.get("docker_create_pid")
        create_started = run.get("docker_create_started")
        if type(create_pid) is int and create_pid > 0 and pid_alive(create_pid):
            current_started = process_started(create_pid)
            if not create_started or current_started is None or current_started == create_started:
                return False
        permit_path = run.get("docker_create_permit_path")
        if run.get("docker_create_uncertain") is True and isinstance(permit_path, str):
            try:
                with Path(permit_path).open("rb"):
                    pass
            except FileNotFoundError:
                # The supervised helper never received its permit, so it could not invoke Docker.
                return True
            except OSError:
                return False
    if target is None and (host != os.environ.get("DOCKER_HOST") or (not host and os.environ.get("DOCKER_CONTEXT"))):
        # The Docker CLI prefers DOCKER_HOST, then DOCKER_CONTEXT. Absence on another daemon proves nothing.
        return False
    recorded = run.get("docker_daemon_id")
    if recorded and docker.daemon_id(target) != recorded:
        # The context or host now reaches a different daemon, so absence there proves nothing.
        return False
    if run.get("docker_create_inflight") is True:
        if run.get("docker_create_uncertain") is True:
            return bool(recorded) and docker.settle_uncertain_create(target, name)
        present = docker.review_container_present(target, name)
        if present is None:
            return False
    return docker.remove_review_container(target, name)


def _cleanup_snapshot(run: dict) -> tuple[object, ...]:
    """Fields that must stay stable while a Docker cleanup probe is in progress."""
    return (
        run.get("status"),
        attempt_owner(run),
        run.get("execution_claim"),
        run.get("docker_context"),
        run.get("docker_config_dir"),
        run.get("docker_host"),
        run.get("docker_daemon_id"),
        run.get("docker_create_inflight"),
        run.get("docker_create_supervised"),
        run.get("docker_create_uncertain"),
        run.get("docker_create_pid"),
        run.get("docker_create_started"),
        run.get("docker_create_permit_path"),
    )


def settle_abandoned(
    state: State,
    store: RequestStore,
    request_id: str,
    run: dict,
    context: str | None,
    history: dict[str, dict],
    reason: str = _WORKER_EXITED,
) -> dict:
    """Confirm cleanup, then publish an outcome if the attempt still has the same owner."""
    run_id = run["id"]
    with state.transition():
        current = next(row for row in store.runs(request_id) if row["id"] == run_id)
        if (current["status"], attempt_owner(current), current.get("execution_claim")) != (
            run["status"],
            attempt_owner(run),
            run.get("execution_claim"),
        ):
            return current
        run = current
        cleanup_snapshot = _cleanup_snapshot(run)
    running = run["status"] == "running"
    terminal_cleanup = terminal_cleanup_pending(run)
    cleaned = not (running or terminal_cleanup) or remove_attempt_container(run, context)
    with state.transition():
        current = next(row for row in store.runs(request_id) if row["id"] == run_id)
        if _cleanup_snapshot(current) != cleanup_snapshot:
            return current
        if not cleaned:
            if current.get("docker_cleanup_confirmed") is True or current.get("reason") == _CLEANUP_PENDING:
                return current
            return store.update_run(request_id, run_id, reason=_CLEANUP_PENDING)
        if running:
            state.clear_running(run_id)
        if profile := run.get("profile"):
            state.clear_review_account(profile, run_id)
        if terminal_cleanup:
            settled = store.update_run(
                request_id,
                run_id,
                reason=current.get("pending_reason") or current.get("reason"),
                pending_reason=None,
                docker_cleanup_confirmed=True,
                docker_create_inflight=False,
                docker_create_uncertain=False,
                docker_create_pid=None,
                docker_create_started=None,
            )
        else:
            if run_id not in history:
                # The worker may have saved its result while cleanup ran.
                history = recovery_history(state)
            status, reason = recovered_run(state, history, current, reason)
            settled = store.update_run(
                request_id,
                run_id,
                status=status,
                reason=reason,
                docker_cleanup_confirmed=True,
                docker_create_inflight=False,
                docker_create_uncertain=False,
                docker_create_pid=None,
                docker_create_started=None,
            )
    docker.release_target(docker.target_from_run(run))
    return settled


def _check_worker_symlinks(repo: Path) -> None:
    """Keep a submitted checkout from linking to the runner's other mounts."""
    for path in repo.rglob("*"):
        if path.is_symlink():
            target = path.readlink()
            if target.is_absolute() or ".." in target.parts:
                raise ConfigError("Remote review input contains a symbolic link that could leave the checkout.")


class GroupedReviews:
    """Create frozen review requests and run one isolated attempt per profile."""

    def __init__(
        self,
        config: Config,
        state: State,
        context: str | None,
        source_dir: Path,
        *,
        image: str | None = None,
        checkout_root: Path | None = None,
    ) -> None:
        self.config, self.state, self.context, self.source_dir = config, state, context, Path(source_dir)
        self.image = image
        self.store = RequestStore(state, checkout_root=checkout_root)
        self._execution_lock = threading.Lock()
        self._executing: set[str] = set()
        self._cancellations: dict[str, threading.Event] = {}

    def create(
        self,
        repo: str,
        profiles: list[str],
        *,
        base: str | None = None,
        local: bool = False,
        include_untracked: bool = False,
        config: Config | None = None,
        expected_checkout: str | None = None,
        expected_repository: str | None = None,
        github_account: str | None = None,
    ) -> tuple[dict, list[dict]]:
        current = config or self.config
        if not profiles:
            raise ConfigError("Choose at least one profile with --profile NAME.")
        if len(set(profiles)) != len(profiles):
            raise ConfigError("Choose each profile only once.")
        for profile in profiles:
            current.profile(profile)
        try:
            repo_path = onboard.repository_path(repo)
        except RuntimeError as exc:
            raise ConfigError(f"Could not expand the repository path: {exc}") from None
        if not repo_path.is_absolute():
            repo_path = current.root / repo_path
        inside = contained_path(current.root, repo_path)
        if inside is None:
            raise ConfigError(f"repository must be inside the configured root: {current.root}")
        try:
            resolve_path(inside)  # raises on a symlink loop
        except (OSError, RuntimeError) as exc:
            raise ConfigError(f"Could not resolve the repository path: {exc}") from None
        repo_path = inside
        if expected_checkout is not None and not onboard.is_checkout(repo_path, expected_checkout):
            raise ConfigError("The selected checkout changed. Check the repository path again before starting.")
        if expected_repository is not None and (
            Path(expected_repository).is_absolute()
            or "\\" in expected_repository
            or any(part in {"", ".."} for part in expected_repository.split("/"))
            or (expected_repository == "." and repo_path != current.root)
        ):
            raise ConfigError("The saved repository key is invalid. Check the checkout again before starting.")
        repository = onboard.repository_key(current, repo_path)
        if expected_repository is not None and repository != expected_repository:
            raise ConfigError(
                "The saved repository now points to a different checkout. Check it again before starting."
            )
        if not (repo_path / ".git").exists():
            raise ConfigError("Choose the root of a Git checkout for the review request.")
        # The saved input is read through this .git, so it must lead to the checkout's own history and files.
        admission = admit_metadata(repo_path, current.root)
        if not admission.usable:
            raise ConfigError(f"{metadata_problem(repository, current.root)} Nothing was saved.")
        return self.store.create_with_runs(
            repo_path,
            repository,
            base=base,
            local=local,
            include_untracked=include_untracked,
            profiles=profiles,
            github_account=github_account,
            still_admitted=lambda: admit_metadata(repo_path, current.root) == admission,
        )

    def _check_provider(self, provider: str, profile: str) -> None:
        if provider != "pr-agent" or profile != "local" or self.image:
            raise ConfigError("Use --provider pr-agent --profile local on a local Docker host.")
        if not policy.SNAPSHOTS_SUPPORTED:
            raise ConfigError("A local PR-Agent attempt needs macOS or Linux. Offline checks do not run on Windows.")
        local_agent_policy(self.state)

    def add(
        self, request_id: str, profile: str, *, config: Config | None = None, provider: str = "coderabbit"
    ) -> list[dict]:
        if provider == "coderabbit":
            (config or self.config).profile(profile)
        else:
            self._check_provider(provider, profile)
        for previous in self.store.runs(request_id):
            if (
                previous.get("provider", "coderabbit") == provider
                and previous["profile"] == profile
                and (abandoned_run(previous) or terminal_cleanup_pending(previous))
            ):
                previous = settle_abandoned(
                    self.state, self.store, request_id, previous, self.context, recovery_history(self.state)
                )
                if terminal_cleanup_pending(previous):
                    raise ConfigError(_CLEANUP_PENDING)
        return self.store.add_runs(request_id, [profile], provider=provider)

    def retry(self, request_id: str, run_id: str) -> list[dict]:
        previous = next((item for item in self.store.runs(request_id) if item["id"] == run_id), None)
        if previous is None:
            raise ConfigError(f"Run '{run_id}' was not found in request '{request_id}'.")
        if abandoned_run(previous) or terminal_cleanup_pending(previous):
            previous = settle_abandoned(
                self.state, self.store, request_id, previous, self.context, recovery_history(self.state)
            )
            if terminal_cleanup_pending(previous):
                raise ConfigError(_CLEANUP_PENDING)
        if previous["status"] in {"pending", "running"}:
            raise ConfigError(previous.get("reason") or "Wait for this attempt to finish or stop it before retrying.")
        provider = previous.get("provider", "coderabbit")
        if provider != "coderabbit":
            self._check_provider(provider, previous["profile"])
        return self.store.add_runs(request_id, [previous["profile"]], retry_of=run_id, provider=provider)

    def execute(self, request_id: str, runs: list[dict], *, wait: bool = False) -> int:
        request = self.store.read(request_id)
        eligible = [item for item in runs if item.get("status") == "pending"]
        with self._execution_lock:
            if request_id in self._executing:
                raise ConfigError(f"Request '{request_id}' is already being executed.")
            self._executing.add(request_id)
            self._cancellations.update({item["id"]: threading.Event() for item in eligible})
        results: dict[str, int] = {}
        claim = secrets.token_hex(16)
        checks = policy.CheckSet()

        def record_locked(
            item: dict, status: str, reason: str, *, cleanup_confirmed: bool = False, exit_code: int | None = None
        ) -> int:
            # A worker may have persisted its terminal result just before a setup or
            # interrupt exception reaches the coordinator. Never replace that result.
            current = next((row for row in self.store.runs(request_id) if row["id"] == item["id"]), item)
            if current["status"] not in {"pending", "running"} or current.get("execution_claim") not in {None, claim}:
                status = current["status"]
                exit_code = results.get(item["id"])
            else:
                self.store.update_run(
                    request_id,
                    item["id"],
                    status=status,
                    reason=reason,
                    execution_claim=claim,
                    docker_cleanup_confirmed=cleanup_confirmed or is_local(item),
                )
                self.state.cancel_marker(item["id"]).unlink(missing_ok=True)
            code = (
                exit_code
                if exit_code is not None
                else (
                    EXIT_INTERRUPTED
                    if status == "stopped"
                    else EXIT_QUOTA
                    if status == "refused"
                    else EXIT_OK
                    if status in {"complete", "skipped"}
                    else 1
                )
            )
            results[item["id"]] = code
            return code

        def record(
            item: dict, status: str, reason: str, *, cleanup_confirmed: bool = False, exit_code: int | None = None
        ) -> int:
            with self.state.transition():
                return record_locked(item, status, reason, cleanup_confirmed=cleanup_confirmed, exit_code=exit_code)

        def run_one(item: dict, repo_path: Path, base_commit: str) -> int:
            run_id = item["id"]
            target = docker.target_from_run(item)
            cancel = self._cancellations[run_id]
            watcher_done = threading.Event()

            def watch_cancel_marker() -> None:
                while not watcher_done.wait(0.05):
                    if self.state.cancel_requested(run_id):
                        cancel.set()
                        return

            watcher = threading.Thread(target=watch_cancel_marker, daemon=True)
            watcher.start()

            def create_started() -> None:
                with self.state.transition():
                    current = next(row for row in self.store.runs(request_id) if row["id"] == run_id)
                    if current.get("execution_claim") != claim or current["status"] != "running":
                        raise RuntimeError("The attempt no longer belongs to this worker.")
                    self.store.update_run(
                        request_id,
                        run_id,
                        docker_create_inflight=True,
                        docker_create_supervised=True,
                        docker_create_uncertain=False,
                        docker_create_pid=None,
                        docker_create_started=None,
                        docker_create_permit_path=str(target.config_dir.parent / "create-permitted"),
                    )

            def create_process(pid: int) -> None:
                if docker.daemon_id(target) != daemons[run_id]:
                    raise docker.DockerError("The Docker daemon changed before container creation; retry the attempt.")
                with self.state.transition():
                    current = next(row for row in self.store.runs(request_id) if row["id"] == run_id)
                    if current.get("execution_claim") != claim or current["status"] != "running":
                        raise RuntimeError("The attempt no longer belongs to this worker.")
                    self.store.update_run(
                        request_id,
                        run_id,
                        docker_create_pid=pid,
                        docker_create_started=process_started(pid),
                        docker_create_uncertain=True,
                    )

            def create_settled() -> None:
                permit_path = target.config_dir.parent / "create-permitted"
                settled = False
                with self.state.transition():
                    current = next(row for row in self.store.runs(request_id) if row["id"] == run_id)
                    if current.get("execution_claim") == claim and current["status"] == "running":
                        self.store.update_run(
                            request_id,
                            run_id,
                            docker_create_inflight=False,
                            docker_create_uncertain=False,
                            docker_create_pid=None,
                            docker_create_started=None,
                            docker_create_permit_path=None,
                        )
                        settled = True
                if settled:
                    permit_path.unlink(missing_ok=True)

            @contextmanager
            def start_guard():
                with self.state.transition():
                    yield not self.state.cancel_requested(run_id)

            try:
                if is_local(item):
                    self._check_provider(item["provider"], item["profile"])
                    rc = run_pr_agent_attempt(self.state, run_id, request, repo_path, cancel, self.context)
                else:
                    scope = ["--base-commit", base_commit, "--agent"]
                    scope.append("--uncommitted" if request["local"] else "--committed")
                    rc = run_review(
                        self.config,
                        self.state,
                        repo_arg=str(repo_path),
                        profile_override=item["profile"],
                        wait=wait,
                        dry_run=False,
                        max_files=150,
                        review_args=scope,
                        docker_context=target or self.context,
                        source_dir=self.source_dir,
                        request_id=run_id,
                        cancellation=cancel,
                        selection=Selection(repo_path, request["repository"], item["profile"]),
                        expected_head=request["head"],
                        recoverable_container=True,
                        check_set=checks,
                        on_create_started=create_started,
                        on_create_process=create_process,
                        on_create_settled=create_settled,
                        start_guard=start_guard,
                        **({"image": self.image, "worker_runtime": True} if self.image else {}),
                    )
            except (ConfigError, docker.DockerError, OSError) as exc:
                with self.state.transition():
                    if isinstance(exc, docker.CleanupPendingError):
                        current = next((row for row in self.store.runs(request_id) if row["id"] == run_id), item)
                        if current["status"] == "running" and current.get("execution_claim") == claim:
                            pending_code = exc.exit_code
                            if self.state.cancel_requested(run_id):
                                status, pending_reason = "stopped", "stopped by user"
                            elif pending_code in {EXIT_QUOTA, EXIT_RATE_LIMITED}:
                                status = "refused"
                                pending_reason = (
                                    "hourly allowance is full"
                                    if pending_code == EXIT_QUOTA
                                    else "CodeRabbit's own review limit is reached"
                                )
                            else:
                                status, pending_reason = "failure", str(exc)
                            fields = {
                                "status": status,
                                "reason": _CLEANUP_PENDING,
                                "pending_reason": pending_reason,
                                "docker_cleanup_confirmed": False,
                            }
                            if isinstance(exc, docker.CreatePendingError):
                                fields["docker_create_inflight"] = True
                            if pending_code is not None:
                                fields["pending_exit_code"] = pending_code
                            self.store.update_run(request_id, run_id, **fields)
                            results[run_id] = 1
                            return 1
                    if self.state.cancel_requested(run_id):
                        return record_locked(item, "stopped", "stopped by user")
                    return record_locked(item, "failure", str(exc))
            finally:
                watcher_done.set()
                watcher.join()
            if rc == EXIT_INTERRUPTED:
                result = record(item, "stopped", "stopped by user", cleanup_confirmed=True)
                docker.release_target(target)
                return result
            if rc == EXIT_QUOTA:
                with self.state.transition():
                    if cancel.is_set() or self.state.cancel_requested(run_id):
                        result = record_locked(item, "stopped", "stopped by user", cleanup_confirmed=True)
                        docker.release_target(target)
                        return result
                    nxt = self.state.next_slot(item["profile"], self.config.profile(item["profile"]).limit)
                    reason = "hourly allowance is full"
                    if nxt is not None:
                        reason += f"; next slot at {utc_iso(nxt)}"
                    result = record_locked(item, "refused", reason, cleanup_confirmed=True)
                    docker.release_target(target)
                    return result
            if rc == EXIT_RATE_LIMITED:
                reset_at = (self.state.provider_limit(item["profile"]) or {}).get("reset_at")
                reason = "CodeRabbit's own review limit is reached"
                if isinstance(reset_at, (int, float)):
                    reason += f"; it resets at {utc_iso(reset_at)}"
                result = record(item, "refused", reason, cleanup_confirmed=True, exit_code=EXIT_RATE_LIMITED)
                docker.release_target(target)
                return result
            history = next((row for row in reversed(self.state.read_runs()) if row.get("request_id") == run_id), None)
            evidence = self.state.read_evidence(run_id) or {}
            result = (history or {}).get("result", "")
            status = (
                attempt_outcome(result, evidence)
                if rc == EXIT_OK and result in {"success", "reused", "skipped"}
                else "failure"
            )
            if status == "skipped":
                result = record(
                    item,
                    "skipped",
                    "No patch to review" if item.get("provider") == "pr-agent" else "CodeRabbit skipped this review",
                    cleanup_confirmed=True,
                )
                docker.release_target(target)
                return result
            if status == "complete":
                outcome = record(item, "complete", result, cleanup_confirmed=True)
            else:
                evidence_reason = attempt_reason(result, evidence)
                outcome = record(
                    item,
                    "failure",
                    evidence_reason or f"review exited with status {rc}",
                    cleanup_confirmed=True,
                    exit_code=rc or 1,
                )
            docker.release_target(target)
            return outcome

        def settle_undispatched(
            status: str, reason: str, candidates: list[dict] | None = None, *, cleanup_confirmed: bool = False
        ) -> None:
            # The durable token covers a write interrupted before appending to claimed.
            with self.state.transition():
                rows = {row["id"]: row for row in self.store.runs(request_id)}
                for item in eligible if candidates is None else candidates:
                    row = rows[item["id"]]
                    if row["status"] == "pending" or row.get("execution_claim") == claim:
                        if item["id"] not in results:
                            if self.state.cancel_requested(item["id"]):
                                record_locked(item, "stopped", "stopped by user", cleanup_confirmed=cleanup_confirmed)
                            else:
                                record_locked(item, status, reason, cleanup_confirmed=cleanup_confirmed)

        claimed = []
        targets: dict[str, docker.DockerTarget] = {}
        daemons: dict[str, str] = {}
        try:
            try:
                pending_before_probe = {row["id"] for row in self.store.runs(request_id) if row["status"] == "pending"}
                for item in eligible:
                    if item["id"] not in pending_before_probe or is_local(item):
                        continue
                    try:
                        target = docker.pin_target(self.context, self.state.root, request_id, item["id"])
                        targets[item["id"]] = target
                        if self.image:
                            docker.verify_worker_runtime(target, self.image)
                        daemon = docker.daemon_id(target)
                        if daemon is None:
                            raise docker.DockerError("Could not identify the Docker daemon for this review.")
                        daemons[item["id"]] = daemon
                    except (ConfigError, docker.DockerError, OSError, RuntimeError) as exc:
                        record(item, "failure", str(exc), cleanup_confirmed=True)
                with self.state.transition():
                    pending = {
                        row["id"]
                        for row in self.store.runs(request_id)
                        if row["status"] == "pending" and (row["id"] in targets or is_local(row))
                    }
                    for item in eligible:
                        if item["id"] in pending:
                            target = targets.get(item["id"])
                            pinned = (
                                {
                                    "docker_daemon_id": daemons[item["id"]],
                                    "docker_context": target.context,
                                    "docker_config_dir": str(target.config_dir),
                                    "docker_host": None,
                                }
                                if target
                                else {}
                            )
                            updated = self.store.update_run(
                                request_id,
                                item["id"],
                                status="running",
                                reason="",
                                worker_pid=os.getpid(),
                                worker_started=process_started(os.getpid()),
                                execution_claim=claim,
                                **pinned,
                            )
                            claimed.append({**item, **updated})
                if not claimed:
                    return aggregate_exit_codes(results.values())
                with self.store.materialize(request_id) as repo_path:
                    if self.image:
                        try:
                            _check_worker_symlinks(repo_path)
                        except ConfigError as exc:
                            settle_undispatched("failure", str(exc), cleanup_confirmed=True)
                            return aggregate_exit_codes(results.values(), default=1)
                    with ThreadPoolExecutor(max_workers=max(1, len({item["profile"] for item in claimed}))) as pool:
                        futures = {}
                        try:
                            effective_base = request["head"] if request["local"] else request["base"]
                            for item in claimed:
                                submitted = threading.Event()
                                accepted = threading.Event()

                                def gated_run(target=item, ready=submitted, go=accepted):
                                    ready.wait()
                                    if not go.is_set():
                                        return 1
                                    return run_one(target, repo_path, effective_base)

                                try:
                                    future = pool.submit(gated_run)
                                    futures[future] = item
                                    accepted.set()
                                except (ConfigError, docker.DockerError, OSError, RuntimeError) as exc:
                                    submitted_ids = {row["id"] for row in futures.values()}
                                    undispatched = [
                                        candidate for candidate in claimed if candidate["id"] not in submitted_ids
                                    ]
                                    settle_undispatched("failure", str(exc), undispatched)
                                    raise
                                finally:
                                    submitted.set()
                            for future in as_completed(futures):
                                item = futures[future]
                                try:
                                    future.result()
                                except Exception as exc:
                                    record(item, "failure", str(exc))
                        except KeyboardInterrupt:
                            for future, item in futures.items():
                                self._cancellations[item["id"]].set()
                                if not future.cancel() and not is_local(item):
                                    target = docker.target_from_run(item) or self.context
                                    stop_running(self.state, target, item["id"])
                            # Executor shutdown waits for every started worker. Their
                            # own outcomes must be recorded before fallback statuses.
                            for future, item in futures.items():
                                if future.cancelled():
                                    record(item, "stopped", "interrupted by user")
                                else:
                                    try:
                                        future.result()
                                    except Exception as exc:
                                        record(item, "failure", str(exc))
                            for item in claimed:
                                if item["id"] not in results:
                                    record(item, "stopped", "interrupted by user")
            except (ConfigError, docker.DockerError, OSError, RuntimeError) as exc:
                settle_undispatched("failure", str(exc))
                if results:
                    print(f"grouped review setup or cleanup failed: {exc}", file=sys.stderr)
                return aggregate_exit_codes(results.values(), default=1)
            except KeyboardInterrupt:
                settle_undispatched("stopped", "interrupted by user")
                return aggregate_exit_codes(results.values(), default=EXIT_INTERRUPTED)
            return aggregate_exit_codes(results.values())
        finally:
            try:
                rows = {row["id"]: row for row in self.store.runs(request_id)}
                for run_id, target in targets.items():
                    row = rows.get(run_id, {})
                    if row.get("execution_claim") is None or row.get("docker_cleanup_confirmed") is True:
                        docker.release_target(target)
            finally:
                # The in-memory reset must run even when the durable read above raises, so a
                # later call on this coordinator never reports a request that is no longer executing.
                with self._execution_lock:
                    self._executing.discard(request_id)
                    for item in eligible:
                        self._cancellations.pop(item["id"], None)

    def stop_run(self, run_id: str) -> StopResult | None:
        """Stop a grouped attempt by run ID, or return None for a standalone review."""
        for request in self.store.list():
            if any(run["id"] == run_id for run in self.store.runs(request["id"])):
                return self.stop(request["id"], run_id)[run_id]
        return None

    def stop(self, request_id: str, run_id: str | None = None) -> dict[str, StopResult]:
        self.store.read(request_id)
        runs = self.store.runs(request_id)
        targets = [
            item
            for item in runs
            if (run_id is not None and item["id"] == run_id)
            or (run_id is None and item["status"] in {"pending", "running"})
        ]
        if run_id is not None and not targets:
            raise ConfigError(f"Run '{run_id}' was not found in request '{request_id}'.")
        result: dict[str, StopResult] = {}
        running: list[tuple[str, dict]] = []
        with self.state.transition():
            latest_runs = {entry["id"]: entry for entry in self.store.runs(request_id)}
            for item in targets:
                latest = latest_runs.get(item["id"], item)
                outcome: StopResult = {
                    "stop_requested": latest["status"] in {"pending", "running"},
                    "docker_confirmed": None,
                    "status": latest["status"],
                }
                if run_id is not None or outcome["stop_requested"]:
                    result[item["id"]] = outcome
                if not outcome["stop_requested"]:
                    continue
                self.state.request_cancel(item["id"])
                with self._execution_lock:
                    cancel = self._cancellations.get(item["id"])
                if cancel is not None:
                    cancel.set()
                if latest["status"] == "pending":
                    self.store.update_run(request_id, item["id"], status="stopped", reason="stopped by user")
                    self.state.cancel_marker(item["id"]).unlink(missing_ok=True)
                    outcome["status"] = "stopped"
                else:
                    # Offline checks observe the marker directly and have no named CodeRabbit container to stop.
                    if not is_local(latest):
                        running.append((item["id"], latest))
        for target_id, latest in running:
            result[target_id]["docker_confirmed"] = self._confirm_stop(target_id, latest)
        return result

    def _confirm_stop(self, run_id: str, run: dict) -> bool:
        target = docker.target_from_run(run) or run.get("docker_context", self.context)
        daemon_id = run.get("docker_daemon_id")
        try:
            if daemon_id:
                if docker.daemon_id(target) != daemon_id:
                    return False
            elif self.image:
                return False
            return docker.stop_container(target, f"fluffle-{run_id}")
        except (docker.DockerError, TimeoutError, OSError):
            return False

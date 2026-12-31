"""Docker invocations. Every container is disposable and hardened the same way."""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import TextIO
from urllib.parse import quote

from .config import DEFAULT_RUNNER_LIMITS, RunnerLimits, spelled_on_disk

IMAGE_TAG = "fluffle:local"
# Explicit upstream commands prevent the CLI's implicit review mode from skipping the review ledger.
UPSTREAM_COMMANDS = frozenset(
    {
        "api",
        "auth",
        "code",
        "completion",
        "config",
        "doctor",
        "help",
        "pullrequest",
        "skills",
        "stats",
        "usage",
        "verify",
    }
)
# A tmpfs inside the container, not a host temp directory.
TMPFS_SPEC = "/tmp:rw,nosuid,size=64m"  # noqa: S108  # nosec B108
_BUILD_LOCK = threading.Lock()  # concurrent reviews share one image build
_CREATE_FENCE_LABEL = "io.fluffle.create-fence"
ACCOUNT_LINE = re.compile(r"^\s*Account\s*:\s*\S", re.IGNORECASE | re.MULTILINE)


class DockerError(RuntimeError):
    """Docker is missing, unreachable, or a build failed."""


class CleanupPendingError(DockerError):
    """A created review container may remain because Docker did not confirm removal."""

    def __init__(self, message: str, *, exit_code: int | None = None) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class CreatePendingError(CleanupPendingError):
    """The daemon may still be processing a timed-out create request."""


@dataclass(frozen=True)
class DockerTarget:
    """An exported Docker context imported into an attempt-owned private config directory."""

    config_dir: Path
    context: str


DockerContext = str | DockerTarget | None


def _snapshot_run(args: list[str], *, timeout: int) -> subprocess.CompletedProcess[str]:
    try:
        return _run_captured(args, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise DockerError(
            "Docker context snapshot timed out. Check that the Docker daemon is responding, then retry."
        ) from exc


def pin_target(context: str | None, state_dir: Path, request_id: str, run_id: str) -> DockerTarget:
    """Snapshot the selected context, including its endpoint and TLS material, for one attempt."""
    source = context
    temporary_source = False
    if not source and os.environ.get("DOCKER_HOST"):
        source = f"fluffle-source-{uuid.uuid4().hex}"
        options = [f"host={os.environ['DOCKER_HOST']}"]
        if os.environ.get("DOCKER_TLS") or os.environ.get("DOCKER_TLS_VERIFY"):
            docker_config_dir = Path(os.environ.get("DOCKER_CONFIG", Path.home() / ".docker")).expanduser()
            cert_dir = Path(os.environ.get("DOCKER_CERT_PATH") or docker_config_dir).expanduser()
            if os.environ.get("DOCKER_TLS_VERIFY") and not (cert_dir / "ca.pem").is_file():
                raise DockerError(
                    "DOCKER_TLS_VERIFY is set but its CA certificate is missing; "
                    "restore the certificate or fix DOCKER_CERT_PATH."
                )
            for name in ("ca", "cert", "key"):
                path = cert_dir / f"{name}.pem"
                if path.is_file():
                    options.append(f"{name}={path}")
            if not os.environ.get("DOCKER_TLS_VERIFY"):
                options.append("skip-tls-verify=true")
        try:
            created = _snapshot_run(["docker", "context", "create", source, "--docker", ",".join(options)], timeout=30)
        except DockerError:
            with suppress(DockerError, OSError, subprocess.SubprocessError):
                _snapshot_run(["docker", "context", "rm", "--force", source], timeout=30)
            raise
        if created.returncode != 0:
            raise DockerError("Could not snapshot the configured Docker host.")
        temporary_source = True
    if not source and not temporary_source:
        source = os.environ.get("DOCKER_CONTEXT") or active_context(None)
    if not source:
        raise DockerError("Could not identify the active Docker context for this review.")
    directory = state_dir / "docker-targets" / request_id / run_id
    config_dir = directory / "config"
    exported = directory / "context.tar"
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        restrict_directory(directory)
        result = _snapshot_run(["docker", "context", "export", source, str(exported)], timeout=30)
        if result.returncode != 0 or not exported.is_file():
            raise DockerError("Could not snapshot the selected Docker context.")
        os.chmod(exported, 0o600)
        pinned_name = f"fluffle-{run_id}"
        imported = _snapshot_run(
            ["docker", "--config", str(config_dir), "context", "import", pinned_name, str(exported)], timeout=30
        )
        if imported.returncode != 0:
            raise DockerError("Could not import the pinned Docker context.")
        docker_config_dir = Path(os.environ.get("DOCKER_CONFIG", Path.home() / ".docker")).expanduser()
        source_config = docker_config_dir / "config.json"
        try:
            client_config = json.loads(source_config.read_text(encoding="utf-8"))
        except FileNotFoundError:
            client_config = {}
        except (OSError, json.JSONDecodeError) as exc:
            raise DockerError(f"Could not read Docker client proxy settings: {exc}") from None
        private_config = {}
        if isinstance(client_config, dict):
            if isinstance(client_config.get("proxies"), dict):
                private_config["proxies"] = client_config["proxies"]
            if isinstance(client_config.get("HttpHeaders"), dict) and all(
                isinstance(key, str) and isinstance(value, str) for key, value in client_config["HttpHeaders"].items()
            ):
                private_config["HttpHeaders"] = client_config["HttpHeaders"]
            if isinstance(client_config.get("cliPluginsExtraDirs"), list) and all(
                isinstance(path, str) for path in client_config["cliPluginsExtraDirs"]
            ):
                private_config["cliPluginsExtraDirs"] = client_config["cliPluginsExtraDirs"]
        if private_config:
            config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            (config_dir / "config.json").write_text(json.dumps(private_config), encoding="utf-8")
            os.chmod(config_dir / "config.json", 0o600)
        plugins_dir = docker_config_dir / "cli-plugins"
        if plugins_dir.is_dir():
            import shutil

            shutil.copytree(plugins_dir, config_dir / "cli-plugins", dirs_exist_ok=True, symlinks=True)
        restrict_directory(config_dir)
        return DockerTarget(config_dir, pinned_name)
    except BaseException:
        import shutil

        shutil.rmtree(directory, ignore_errors=True)
        raise
    finally:
        exported.unlink(missing_ok=True)
        if temporary_source:
            with suppress(DockerError, OSError, subprocess.SubprocessError):
                _run_captured(["docker", "context", "rm", "--force", source], timeout=30)


def release_target(target: DockerTarget | None) -> None:
    """Remove the private context copy after its attempt no longer needs Docker recovery."""
    if target is None:
        return
    import shutil

    shutil.rmtree(target.config_dir.parent, ignore_errors=True)


def target_from_run(run: dict) -> DockerTarget | None:
    config_dir = run.get("docker_config_dir")
    context = run.get("docker_context")
    if isinstance(config_dir, str) and isinstance(context, str) and context:
        return DockerTarget(Path(config_dir), context)
    return None


def target_for_attempt(state_root: Path, request_id: str, run_id: str) -> DockerTarget:
    """Reconstruct the private target path from stable attempt IDs after a worker crash."""
    return DockerTarget(state_root / "docker-targets" / request_id / run_id / "config", f"fluffle-{run_id}")


def _remove_or_raise(context: DockerContext, name: str, *, exit_code: int | None = None) -> None:
    if not remove_review_container(context, name):
        raise CleanupPendingError("Docker could not confirm container cleanup.", exit_code=exit_code)


def _base(context: DockerContext) -> list[str]:
    cmd = ["docker"]
    if context:
        if isinstance(context, DockerTarget):
            cmd += ["--config", str(context.config_dir), "--context", context.context]
        else:
            cmd += ["--context", context]
    return cmd


def restrict_directory(path: Path) -> None:
    """Restrict context snapshots and their TLS keys to the current user."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(path, 0o700)


def hardening_args() -> list[str]:
    return [
        "--read-only",
        "--tmpfs",
        TMPFS_SPEC,
        "--security-opt",
        "no-new-privileges",
        "--cap-drop",
        "ALL",
        "-e",
        "HOME=/auth-home",
    ]


def limit_args(limits: RunnerLimits) -> list[str]:
    """Memory, CPU and process limits for a runner container; a None limit is left off."""
    return [
        *([f"--memory={limits.memory}"] if limits.memory is not None else []),
        *([f"--cpus={limits.cpus}"] if limits.cpus is not None else []),
        *([f"--pids-limit={limits.pids}"] if limits.pids is not None else []),
    ]


def user_args() -> list[str]:
    """Run as the host user on POSIX. Docker Desktop on Windows manages ownership itself."""
    if hasattr(os, "getuid"):
        return ["--user", f"{os.getuid()}:{os.getgid()}"]
    return []


def mount_args(source: Path, target: str, readonly: bool) -> list[str]:
    src = str(source)
    if "," in src or "," in target:
        raise DockerError(f"paths containing commas cannot be mounted: {src}")
    spec = f"type=bind,source={src},target={target}"
    if readonly:
        spec += ",readonly"
    return ["--mount", spec]


# The grace period for `docker stop` is 10 seconds; this leaves room on top of it.
STOP_TIMEOUT_SECONDS = 30
# Three runtime probes must fit within the SSH request deadline.
_WORKER_PROBE_TIMEOUT_SECONDS = 30


def _run_captured(
    args: list[str], timeout: float = 900, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(args, capture_output=True, text=True, check=False, timeout=timeout, env=env)
    except FileNotFoundError:
        raise DockerError("The docker command was not found. Install Docker and start it.") from None


def _terminate_create_tree(proc: subprocess.Popen, *, force: bool = False, windows: bool | None = None) -> None:
    """Stop the supervised helper and its Docker child without waiting on inherited output pipes."""
    is_windows = os.name == "nt" if windows is None else windows
    if is_windows:
        try:
            killed = subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            killed = None
        if killed is not None and killed.returncode == 0:
            return
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL if force else signal.SIGTERM)
            return
        except (OSError, TypeError):
            pass
    with suppress(OSError, ProcessLookupError):
        proc.kill() if force else proc.terminate()


def _run_create_supervised(
    args: list[str], timeout: float, on_process: Callable[[int], None], permit_path: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Persist the waiting helper and a durable permit marker before Docker create can run."""
    helper = (
        "import os, signal, subprocess, sys\n"
        "child = None\n"
        "permit = sys.argv[1]\n"
        "def stop(*_):\n"
        "    if child is not None and child.poll() is None: child.terminate()\n"
        "    raise SystemExit(143)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "if sys.stdin.buffer.read(1) != b'1': raise SystemExit(125)\n"
        "if permit != '-':\n"
        "    fd = os.open(permit, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)\n"
        "    with os.fdopen(fd, 'wb') as marker: marker.flush(); os.fsync(marker.fileno())\n"
        "child = subprocess.Popen(sys.argv[3:], stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n"
        "out, err = child.communicate()\n"
        "sys.stdout.buffer.write(out); sys.stderr.buffer.write(err)\n"
        "raise SystemExit(child.returncode)\n"
    )
    proc = subprocess.Popen(
        # -P: without it, -c imports from the current directory first, which can be the checkout under review.
        [sys.executable, "-P", "-c", helper, str(permit_path) if permit_path is not None else "-", "--", *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=os.name != "nt",
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
    )
    try:
        on_process(proc.pid)
        assert proc.stdin is not None
        proc.stdin.write(b"1")
        proc.stdin.close()
        proc.stdin = None
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _terminate_create_tree(proc)
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired as wait_exc:
            _terminate_create_tree(proc, force=True)
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired as final_exc:
                stdout = final_exc.output or wait_exc.output or b""
                stderr = final_exc.stderr or wait_exc.stderr or b""
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream is not None:
                        with suppress(OSError):
                            stream.close()
        raise subprocess.TimeoutExpired(args, timeout, output=stdout, stderr=stderr) from exc
    except BaseException:
        with suppress(OSError):
            if proc.stdin is not None:
                proc.stdin.close()
            proc.terminate()
        with suppress(subprocess.SubprocessError, OSError):
            proc.wait(timeout=5)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                with suppress(OSError):
                    stream.close()
        raise
    return subprocess.CompletedProcess(
        args, proc.returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace")
    )


def check_daemon(context: DockerContext) -> tuple[bool, str]:
    """Return (reachable, server_version_or_last_error_line)."""
    proc = _run_captured([*_base(context), "info", "--format", "{{.ServerVersion}}"])
    if proc.returncode == 0:
        return True, proc.stdout.strip()
    lines = (proc.stderr or proc.stdout).strip().splitlines()
    return False, lines[-1] if lines else "docker info failed"


def verify_worker_runtime(context: DockerContext, image: str) -> None:
    """Require a local, rootless daemon and a prebuilt immutable runner for remote input."""
    if not context or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise DockerError("Set a named rootless Docker context and a prebuilt sha256 runner image ID.")
    context_name = context.context if isinstance(context, DockerTarget) else context
    try:
        endpoint = _run_captured(
            [*_base(context), "context", "inspect", "--format", "{{.Endpoints.docker.Host}}", context_name],
            timeout=_WORKER_PROBE_TIMEOUT_SECONDS,
        )
        if endpoint.returncode or not endpoint.stdout.strip().startswith("unix:///"):
            raise DockerError("The worker Docker context must use a local Unix socket.")
        security = _run_captured(
            [*_base(context), "info", "--format", "{{range .SecurityOptions}}{{println .}}{{end}}"],
            timeout=_WORKER_PROBE_TIMEOUT_SECONDS,
        )
        if security.returncode or "name=rootless" not in security.stdout.splitlines():
            raise DockerError("The worker Docker daemon must run in rootless mode.")
        pinned = _run_captured(
            [*_base(context), "image", "inspect", "--format", "{{.Id}}", image],
            timeout=_WORKER_PROBE_TIMEOUT_SECONDS,
        )
        if pinned.returncode or pinned.stdout.strip() != image:
            raise DockerError("The approved worker image ID is unavailable in the selected Docker context.")
    except subprocess.TimeoutExpired as exc:
        raise DockerError("Worker Docker probe timed out. Check the Docker daemon and retry.") from exc


def image_id(context: DockerContext, image: str) -> str | None:
    """The ID a tag names now, or None when Docker does not say."""
    try:
        found = _run_captured([*_base(context), "image", "inspect", "--format", "{{.Id}}", image], timeout=10)
    except (subprocess.TimeoutExpired, DockerError):
        return None
    if found.returncode != 0:
        return None
    name = found.stdout.strip()
    # Podman's docker command prints the ID without the algorithm.
    return f"sha256:{name}" if re.fullmatch(r"[0-9a-f]{64}", name) else name


# Without buildx, Docker says the first by default and the second with DOCKER_BUILDKIT=1.
_NO_BUILDKIT = re.compile(r"requires BuildKit|buildx component is missing")
BUILDX_HINT = (
    "Docker built without BuildKit. Unset DOCKER_BUILDKIT if it is 0. If `docker buildx version` fails, install the "
    "buildx plugin (package docker-buildx in Homebrew and Ubuntu, docker-buildx-plugin in Docker's own repositories). "
    "Then try again."
)


def build_image(context: DockerContext, image: str, source_dir: Path) -> str | None:
    """Build the image and return its ID, which stays the same while nothing in the image changes."""
    with _BUILD_LOCK:
        return _build_image(context, image, source_dir)


def _build_image(context: DockerContext, image: str, source_dir: Path) -> str | None:
    if not (source_dir / "Dockerfile").is_file():
        raise DockerError(
            f"Dockerfile not found in {source_dir}. The package is incomplete; reinstall it, or set FLUFFLE_SOURCE."
        )
    # A build record differs every time, and with Docker's containerd image store it is part of the ID.
    env = {**os.environ, "BUILDX_NO_DEFAULT_ATTESTATIONS": "1"}
    proc = _run_captured([*_base(context), "build", "-q", "-t", image, str(source_dir)], env=env)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout).strip()[-2000:]
        hint = f"\n{BUILDX_HINT}" if _NO_BUILDKIT.search(tail) else ""
        raise DockerError(f"image build failed:\n{tail}{hint}")
    # The build can print the ID of the image's configuration, while the tag names its manifest. Ask as a review will.
    return image_id(context, image)


def _stop_cancelled_container(
    proc: subprocess.Popen,
    cancellation: threading.Event,
    finished: threading.Event,
    stop: Callable[[], bool],
) -> None:
    while not finished.wait(0.1):
        if cancellation.is_set():
            break
    else:
        return
    # A cancel can race docker run before the daemon has registered the container name.
    deadline = time.monotonic() + 2
    while proc.poll() is None:
        if stop():
            return
        if time.monotonic() >= deadline:
            # Release the output reader even when the daemon could not confirm the stop.
            with suppress(ProcessLookupError):
                proc.kill()
            return
        finished.wait(0.1)


def run_container(
    args: list[str],
    log_path: Path | None = None,
    on_abort: Callable[[], bool] | None = None,
    *,
    cancellation: threading.Event | None = None,
    recoverable_review: tuple[DockerContext, str] | None = None,
    on_create_started: Callable[[], None] | None = None,
    on_create_process: Callable[[int], None] | None = None,
    on_create_settled: Callable[[], None] | None = None,
    start_guard: Callable[[], AbstractContextManager[bool]] | None = None,
) -> int:
    """Run a container and return its exit code.

    ``on_abort`` is called once the container has started and output capture then fails or is
    interrupted. It stops the container by name, because killing only the attached CLI would leave it running.

    Without ``log_path`` the container inherits stdio, so logins and progress are visible.
    With it, every output line is also appended to ``log_path`` as it arrives, so the
    dashboard can show the live log of a review in progress.
    """
    if log_path is None:
        try:
            return subprocess.run(args, check=False).returncode
        except FileNotFoundError:
            raise DockerError("The docker command was not found. Install Docker and start it.") from None
    # Open the live log first: if the folder or file is not writable, fail before a container
    # exists, so there is nothing to stop and no orphaned process to reap.
    log = _open_log(log_path)
    try:
        if recoverable_review is not None:
            context, name = recoverable_review
            base = _base(context)
            # Creating and starting separately ensures an in-flight create after
            # worker death cannot start a review. Start uses the created ID.
            if on_create_started is not None:
                try:
                    on_create_started()
                except Exception as exc:
                    raise DockerError("Could not save the pending Docker create state.") from exc
            try:
                create_args = [*base, "create", *args[len(base) + 1 :]]
                if on_create_process is None:
                    created = _run_captured(create_args, timeout=60)
                else:
                    permit_path = (
                        context.config_dir.parent / "create-permitted" if isinstance(context, DockerTarget) else None
                    )
                    created = _run_create_supervised(create_args, 60, on_create_process, permit_path)
            except subprocess.TimeoutExpired as exc:
                raise CreatePendingError(
                    "Docker timed out creating the review container; cleanup remains pending."
                ) from exc
            if created.returncode != 0 and on_create_process is not None:
                # A transport failure can leave Docker processing the request after its client exits.
                detail = created.stderr.strip()
                raise CreatePendingError(detail or "Docker did not confirm creation of the review container.")
            if on_create_settled is not None:
                try:
                    on_create_settled()
                except Exception as exc:
                    raise CleanupPendingError("Could not save the settled Docker create state.") from exc
            if created.returncode != 0:
                _remove_or_raise(context, name)
                detail = created.stderr.strip()
                raise DockerError(detail or "Docker could not create the review container.")
            args = [*base, "start", "--attach", created.stdout.strip()]
        with start_guard() if start_guard is not None else nullcontext(True) as permitted:
            if cancellation is not None and cancellation.is_set():
                permitted = False
            if permitted:
                try:
                    proc = subprocess.Popen(
                        args,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        errors="replace",
                        bufsize=1,
                        start_new_session=cancellation is not None,
                    )
                except OSError as exc:
                    if recoverable_review is not None:
                        _remove_or_raise(context, name)
                    if isinstance(exc, FileNotFoundError):
                        raise DockerError("The docker command was not found. Install Docker and start it.") from None
                    raise
        if not permitted:
            if recoverable_review is not None:
                _remove_or_raise(context, name)
            return CANCELLED_BEFORE_START
        stdout_ok = True
        log_ok = True
        watcher = None
        finished = threading.Event()
        if cancellation is not None and on_abort is not None:
            watcher = threading.Thread(target=_stop_cancelled_container, args=(proc, cancellation, finished, on_abort))
            watcher.start()
        try:
            # Popen was given stdout=PIPE, so stdout is always a stream here.
            for line in proc.stdout:  # type: ignore[union-attr]
                # A failed sink must not abandon the review: keep draining the container
                # so it finishes, and report whichever sinks still work.
                if stdout_ok:
                    try:
                        sys.stdout.write(line)
                        sys.stdout.flush()
                    except (OSError, ValueError):
                        stdout_ok = False
                if log_ok:
                    try:
                        log.write(line)
                    except (OSError, ValueError):
                        log_ok = False
            rc = proc.wait()
            if rc != 0 and recoverable_review is not None:
                _remove_or_raise(context, name, exit_code=rc)
            return rc
        except BaseException:
            # A read or interrupt failure leaves the attached CLI running. Reap it and stop the container it
            # started. The steps are independent: a failed kill must not skip the container stop, and no
            # cleanup failure replaces the original error, which is re-raised.
            try:
                proc.kill()
                proc.wait()
            except Exception as exc:
                with suppress(OSError, ValueError):
                    print(f"warning: could not stop the Docker CLI: {exc}", file=sys.stderr)
            if on_abort is not None:
                try:
                    on_abort()
                except Exception as exc:
                    with suppress(OSError, ValueError):
                        print(f"warning: could not stop the container: {exc}", file=sys.stderr)
            raise
        finally:
            finished.set()
            if watcher is not None:
                watcher.join()
            proc.stdout.close()  # type: ignore[union-attr]
    finally:
        try:
            log.close()
        except OSError as exc:
            # A failed flush of the live log is a log problem, not a failed review.
            with suppress(OSError, ValueError):
                print(f"warning: could not finish the live log: {exc}", file=sys.stderr)


def _open_log(path: Path) -> TextIO:
    """Append with owner-only permissions so log offsets survive a quota retry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    return os.fdopen(fd, "a", encoding="utf-8", buffering=1)


def coderabbit_version(context: DockerContext, image: str) -> str:
    args = [
        *_base(context),
        "run",
        "--rm",
        "--network",
        "none",
        *user_args(),
        *hardening_args(),
        "--entrypoint",
        "coderabbit",
        image,
        "--version",
    ]
    proc = _run_captured(args)
    version = proc.stdout.strip()
    if proc.returncode != 0 or not version:
        raise DockerError("Could not read the CodeRabbit CLI version from the runner image.")
    return version


def probe_status(context: DockerContext, image: str, auth_home: Path) -> tuple[bool, str | None]:
    """Return (logged_in, account_line). The account line may contain an email; callers decide whether to show it."""
    args = [
        *_base(context),
        "run",
        "--rm",
        *user_args(),
        *hardening_args(),
        *mount_args(auth_home, "/auth-home", readonly=True),
        image,
        "status",
    ]
    proc = _run_captured(args)
    accounts = [line.strip() for line in proc.stdout.splitlines() if ACCOUNT_LINE.match(line)]
    if proc.returncode != 0 or not accounts:
        return False, None
    return True, accounts[0]


def usage_command(
    context: DockerContext,
    image: str,
    auth_home: Path,
    *,
    agent: bool,
    limits: RunnerLimits = DEFAULT_RUNNER_LIMITS,
) -> list[str]:
    return [
        *_base(context),
        "run",
        "--rm",
        *user_args(),
        *hardening_args(),
        *limit_args(limits),
        *mount_args(auth_home, "/auth-home", readonly=True),
        image,
        "usage",
        *(["--agent"] if agent else []),
    ]


def upstream_command(
    *,
    context: DockerContext,
    image: str,
    auth_home: Path,
    repo: Path | None,
    write_repo: bool,
    writable_home: bool,
    upstream_args: list[str],
    common_dir: Path | None,
    limits: RunnerLimits = DEFAULT_RUNNER_LIMITS,
) -> list[str]:
    command = [
        *_base(context),
        "run",
        "--rm",
        "-i",
        *user_args(),
        *hardening_args(),
        *limit_args(limits),
        *mount_args(auth_home, "/auth-home", readonly=not writable_home),
    ]
    # Docker merges stdout and stderr in TTY mode. Keep them separate for redirected output.
    if sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty():
        command.append("-t")
    if writable_home:
        command.extend(["-e", "FLUFFLE_UPSTREAM_WRITABLE_HOME=1"])
    if repo is not None:
        command.extend(mount_args(repo, "/repo", readonly=not write_repo))
    if common_dir is not None:
        command.extend(mount_args(common_dir, str(common_dir), readonly=True))
    return [*command, image, "upstream", *upstream_args]


def login_command(
    context: DockerContext,
    image: str,
    auth_home: Path,
    extra: list[str],
    *,
    rootless: bool = False,
    limits: RunnerLimits = DEFAULT_RUNNER_LIMITS,
) -> list[str]:
    interactive = ["-i", "-t"] if sys.stdin.isatty() else []
    return [
        *_base(context),
        "run",
        "--rm",
        *interactive,
        *(["--user", "0:0"] if rootless else user_args()),
        *hardening_args(),
        *limit_args(limits),
        *mount_args(auth_home, "/auth-home", readonly=False),
        image,
        "login",
        *extra,
    ]


# The runner reads a review API key from this read-only file. Only the path is in the container's environment.
API_KEY_TARGET = "/run/secrets/coderabbit-api-key"
# Dry runs show where the key would be mounted without creating a file.
API_KEY_DRY_RUN_SOURCE = Path("<temporary-key-file>")


def review_command(
    *,
    context: DockerContext,
    image: str,
    auth_home: Path,
    review_dir: Path,
    repo: Path,
    profile: str,
    limit: int,
    wait: bool,
    request_id: str,
    review_args: list[str],
    expected_head: str | None = None,
    advisory_limit: bool = False,
    name: str | None = None,
    extra_mounts: list[Path] | None = None,
    mirror_checkout: bool = False,
    rootless: bool = False,
    api_key_file: Path | None = None,
    limits: RunnerLimits = DEFAULT_RUNNER_LIMITS,
) -> list[str]:
    key = (
        ["-e", f"CODERABBIT_API_KEY_FILE={API_KEY_TARGET}", *mount_args(api_key_file, API_KEY_TARGET, readonly=True)]
        if api_key_file is not None
        else []
    )
    checkout = "/repo"
    layout = []
    if mirror_checkout:
        # A worktree's .git can be absolute while its submodules' .git and core.worktree
        # point back and forth relatively. Mirror only the admitted directories beneath
        # a private prefix, retaining the ordinary absolute mount for the outer pointer.
        # The container's file system is case-sensitive, so both targets use the names on disk.
        def mirrored(path: Path) -> str:
            return "/fluffle-tree/" + spelled_on_disk(path).as_posix().lstrip("/")

        checkout = mirrored(repo)
        # Other options, such as --config, may still name files under /repo.
        layout = ["-e", f"FLUFFLE_CHECKOUT={checkout}", *mount_args(repo, "/repo", readonly=True)]
        for path in extra_mounts or []:
            layout.extend(mount_args(path, mirrored(path), readonly=True))
        review_args = list(review_args)
        for i, arg in enumerate(review_args):
            if arg.startswith("--dir=") or (i and review_args[i - 1] == "--dir"):
                value = arg.removeprefix("--dir=")
                if value.startswith("/"):
                    relative = PurePosixPath(value).relative_to("/repo")
                    review_args[i] = ("--dir=" if arg.startswith("--dir=") else "") + f"./{relative}"
    return [
        *_base(context),
        "run",
        "--rm",
        *(["--user", "0:0"] if rootless else user_args()),  # rootless UID 0 maps to the worker account
        *hardening_args(),
        *limit_args(limits),
        *(["--name", name] if name else []),
        "-e",
        f"REVIEWS_PER_HOUR={limit}",
        *(["-e", "FLUFFLE_ADVISORY_LIMIT=1"] if advisory_limit else []),
        "-e",
        f"WAIT_FOR_SLOT={'1' if wait else '0'}",
        "-e",
        f"REQUEST_ID={request_id}",
        "-e",
        f"PROFILE_NAME={profile}",
        *(["-e", f"FLUFFLE_PINNED_HEAD={expected_head}"] if expected_head else []),
        *mount_args(auth_home, "/auth-home", readonly=True),
        *layout,
        *mount_args(repo, checkout, readonly=True),
        *mount_args(review_dir, "/reviews", readonly=False),
        *[arg for p in (extra_mounts or []) for arg in mount_args(p, str(p), readonly=True)],
        *key,
        image,
        "review",
        *review_args,
    ]


# Collect short-lived tool usage before Docker can take a first stats sample.
# Isolated Python prevents imports from the mounted snapshot. The marker is
# written after the child exits, so scanner-controlled output cannot replace it.
_METER = """
import resource, subprocess, sys, time
start = time.monotonic()
rc = subprocess.run(sys.argv[1:], check=False).returncode
used = resource.getrusage(resource.RUSAGE_CHILDREN)
cpu = used.ru_utime + used.ru_stime
print(f"\\nFLUFFLE-STATS {cpu:.6f} {used.ru_maxrss} {time.monotonic()-start:.6f}")
sys.exit(rc)
"""
_CHECK_OUTPUT_LIMIT = 1_048_576
_CHECK_STATS_INTERVAL = 1.0


DEFAULT_SCANNER_HOST = "unix:///var/run/docker.sock"


def scanner_host(context: DockerContext) -> str:
    """The local Unix socket of the Docker a review uses, such as the one Colima keeps in its own folder.

    Scanners stay on this machine, so a remote or unknown endpoint gives the standard local socket.
    """
    if not context and os.environ.get("DOCKER_HOST"):
        host = os.environ["DOCKER_HOST"]
    else:
        name = context.context if isinstance(context, DockerTarget) else context
        command = [*_base(context), "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"]
        try:
            found = _run_captured([*command, *([name] if name else [])], timeout=10)
        except (subprocess.TimeoutExpired, DockerError):
            return DEFAULT_SCANNER_HOST
        host = found.stdout.strip() if found.returncode == 0 else ""
    return host if host.startswith("unix:///") and host.isprintable() else DEFAULT_SCANNER_HOST


def _scanner_docker_base(config_dir: Path, host: str) -> list[str]:
    """Run scanner lifecycle commands with an empty, private Docker client config."""
    return ["docker", "--config", str(config_dir), "--host", host]


def _scanner_env() -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8"}


def remove_scanner(name: str, host: str, config_dir: Path | None = None) -> bool:
    """Only a successful removal or an exact absence check frees the slot."""
    if not re.fullmatch(r"fluffle-check-[0-9a-f]{32}", name) or not host.startswith("unix:///"):
        return False

    if config_dir is None:
        with tempfile.TemporaryDirectory(prefix="fluffle-docker-config-") as directory:
            return remove_scanner(name, host, Path(directory))

    def run(*args):
        return subprocess.run(
            [*_scanner_docker_base(config_dir, host), *args],
            capture_output=True,
            env=_scanner_env(),
            timeout=5,
            check=False,
        )

    try:
        if run("rm", "-f", name).returncode == 0:
            return True
        listed = run("ps", "-aq", "--filter", f"name=^/{name}$")
        return listed.returncode == 0 and not listed.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False


@contextmanager
def _created_scanner(command: list[str], name: str, marker: Path | None, timeout: int, config_dir: Path, host: str):
    # Publish the name and socket before contacting Docker so recovery can also find a
    # container created after a client timeout or a crash. Only start on success.
    if marker is not None:
        pending = marker.with_suffix(".tmp")
        # Fluffle 0.0.1 reads only a name and checks the standard socket. It keeps the slot if a socket follows.
        record = name if host == DEFAULT_SCANNER_HOST else f"{name}\n{quote(host, safe=':/')}"
        pending.write_text(record, encoding="ascii")
        pending.replace(marker)
    cleanup = True
    try:
        try:
            created = subprocess.run(
                [*_scanner_docker_base(config_dir, host), *command],
                capture_output=True,
                env=_scanner_env(),
                timeout=min(10, timeout),
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            cleanup = not isinstance(exc, OSError)
            raise DockerError("Cannot create scanner. Check the local Docker daemon.") from exc
        if created.returncode:
            # A name conflict may belong to someone else.
            cleanup = False
            raise DockerError("Cannot create scanner. Check the pinned local image.")
        yield
    finally:
        if cleanup and not remove_scanner(name, host, config_dir):
            raise CleanupPendingError("Scanner cleanup is pending. Check the local Docker daemon.")
        if marker is not None:
            marker.unlink(missing_ok=True)


def run_check(
    image: str,
    repo: Path,
    args: list[str],
    *,
    cpus: float,
    memory_mb: int,
    timeout: int,
    cancellation: threading.Event | None,
    marker: Path | None = None,
    host: str = DEFAULT_SCANNER_HOST,
) -> tuple[int, str, dict]:
    """Run a no-network, resource-limited scanner over a read-only sanitized snapshot."""
    if not (
        re.fullmatch(r"sha256:[0-9a-f]{64}", image)
        or re.fullmatch(r"[0-9a-f]{64}", image)
        or re.fullmatch(r"[a-z0-9][a-z0-9./:_-]*@sha256:[0-9a-f]{64}", image)
    ):
        raise DockerError("The scanner image must be pinned by sha256 digest or immutable image ID.")
    if cpus <= 0 or memory_mb <= 0 or timeout <= 0:
        raise ValueError("scanner CPU, memory, and timeout limits must be positive")
    if not repo.is_dir() or "," in str(repo):
        raise DockerError("The sanitized scanner snapshot is unavailable.")
    name = f"fluffle-check-{uuid.uuid4().hex}"
    metered = bool(args and args[0] in {"ruff", "bandit", "shellcheck", "zizmor", "gitleaks", "opengrep", "semgrep"})
    command = [
        "create",
        "--name",
        name,
        "--log-driver=none",
        "--pull=never",
        "--network=none",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777",  # noqa: S108  # nosec B108
        "--env",
        "HOME=/tmp",
        "--entrypoint=",
        "--read-only",
        "--user",
        "65532:65532",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=128",
        f"--cpus={cpus:g}",
        f"--memory={memory_mb}m",
        "--mount",
        f"type=bind,source={repo},target=/scan,readonly",
        "--workdir=/scan",
        image,
        *(["python", "-I", "-c", _METER] if metered else []),
        *args,
    ]
    stats: dict = {"cpu_percent": None, "peak_memory_mb": None}
    env = _scanner_env()
    captured = bytearray()
    overflow = threading.Event()
    if cancellation is not None and cancellation.is_set():
        return 130, "", stats
    with (
        tempfile.TemporaryDirectory(prefix="fluffle-docker-config-") as directory,
        _created_scanner(command, name, marker, timeout, Path(directory), host),
        measure_container(Path(directory), name, host) as measured,
    ):
        if cancellation is not None and cancellation.is_set():
            return 130, "", stats
        try:
            proc = subprocess.Popen(
                [*_scanner_docker_base(Path(directory), host), "start", "--attach", name],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
            )
        except FileNotFoundError:
            raise DockerError("The docker command was not found. Install Docker and start it.") from None

        def read_output() -> None:
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read(8192)
                if not chunk:
                    return
                remaining = _CHECK_OUTPUT_LIMIT - len(captured)
                if len(chunk) > remaining:
                    captured.extend(chunk[:remaining])
                    overflow.set()
                else:
                    captured.extend(chunk)

        reader = threading.Thread(target=read_output, daemon=True)
        reader.start()
        started = time.monotonic()
        forced = False
        try:
            while proc.poll() is None:
                if (
                    (cancellation is not None and cancellation.is_set())
                    or time.monotonic() - started >= timeout
                    or overflow.is_set()
                ):
                    forced = True
                    break
                time.sleep(0.05)
        finally:
            if forced or sys.exc_info()[0] is not None:
                with suppress(OSError):
                    proc.terminate()
            try:
                rc = proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                rc = proc.wait()
            reader.join(timeout=2)
            proc.stdout.close()
    data = bytes(captured)
    stats.update(measured)
    stats["output_truncated"] = overflow.is_set()
    if forced or overflow.is_set():
        rc = 130 if cancellation is not None and cancellation.is_set() else 124
    body, _, trailer = data.rpartition(b"\nFLUFFLE-STATS ")
    match = re.fullmatch(rb"([0-9]+[.][0-9]{6}) ([0-9]{1,15}) ([0-9]+[.][0-9]{6})\n", trailer)
    if metered and match:
        cpu, rss, elapsed = map(float, match.groups())
        stats.update(
            cpu_seconds=cpu, peak_memory_mb=round(rss / 1024, 2), cpu_percent=round(100 * cpu / max(elapsed, 1e-6), 2)
        )
        data = body
    return rc, data.decode("utf-8", errors="replace"), stats


@contextmanager
def measure_container(context: DockerContext | Path, name: str, host: str = DEFAULT_SCANNER_HOST):
    """Sample Docker stats in a bounded helper while a named container is active."""
    result: dict = {"cpu_percent": None, "peak_memory_mb": None}
    stop = threading.Event()

    def sample() -> None:
        while not stop.is_set():
            try:
                scanner = isinstance(context, Path)
                base = _scanner_docker_base(context, host) if scanner else _base(context)
                proc = subprocess.run(
                    [*base, "stats", "--no-stream", "--format", "{{json .}}", name],
                    capture_output=True,
                    env=_scanner_env() if scanner else None,
                    text=True,
                    check=False,
                    timeout=2,
                )
                if proc.returncode == 0:
                    row = json.loads(proc.stdout)
                    cpu = float(row["CPUPerc"].rstrip("%"))
                    memory_value = row["MemUsage"].split("/")[0].strip().split()[0]
                    match = re.fullmatch(r"([0-9.]+)(KiB|MiB|GiB|KB|MB|GB)?", memory_value, re.IGNORECASE)
                    if not match:
                        raise ValueError("unknown Docker memory unit")
                    memory = float(match[1])
                    unit = (match[2] or "MiB").lower()
                    memory_mb = memory * (1024 if unit in {"gib", "gb"} else 1 / 1024 if unit in {"kib", "kb"} else 1)
                    result["cpu_percent"] = max(result["cpu_percent"] or 0, cpu)
                    result["peak_memory_mb"] = max(result["peak_memory_mb"] or 0, memory_mb)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, json.JSONDecodeError):
                pass
            stop.wait(_CHECK_STATS_INTERVAL)

    worker = threading.Thread(target=sample, daemon=True)
    worker.start()
    try:
        yield result
    finally:
        stop.set()
        worker.join(timeout=3)


def container_logs(context: DockerContext, name: str) -> bytes | None:
    """Everything a container has printed so far, or None if it does not exist.

    Used for reviews that started before live logs were written to disk.
    """
    try:
        proc = subprocess.run([*_base(context), "logs", name], capture_output=True, check=False, timeout=30)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout + proc.stderr


def stop_container(context: DockerContext, name: str) -> bool:
    """Ask Docker to stop a review container. True only when Docker confirms the stop.

    The runner publishes its live entry before Docker has registered the container, so a stop
    can fail for a moment; callers that must not report success early check this result.
    """
    try:
        # --time 10 is Docker's grace period. The CLI request itself needs a cap of its own, or a dead
        # daemon holds the caller for the full capture timeout.
        proc = _run_captured([*_base(context), "stop", "--time", "10", name], timeout=STOP_TIMEOUT_SECONDS)
        return proc.returncode == 0
    except (subprocess.TimeoutExpired, DockerError, OSError):
        # Never raise from here: a caller may be handling another error, and must not lose it.
        return False


# run_container returns this when a Stop arrived before the created container was started.
CANCELLED_BEFORE_START = -1


def daemon_id(context: DockerContext) -> str | None:
    """The unique ID of the daemon a context reaches, or None when Docker cannot say."""
    try:
        proc = _run_captured([*_base(context), "info", "--format", "{{.ID}}"], timeout=10)
    except (subprocess.TimeoutExpired, DockerError):
        return None
    found = proc.stdout.strip()
    return found if proc.returncode == 0 and found else None


def active_context(context: str | None) -> str | None:
    """Name the Docker context a review starts on, so Stop and recovery reach the same daemon later."""
    if context:
        return context
    # Without --context, the Docker CLI uses DOCKER_HOST before DOCKER_CONTEXT. That daemon has no
    # context name, so grouped attempts record DOCKER_HOST itself.
    if os.environ.get("DOCKER_HOST"):
        return None
    if os.environ.get("DOCKER_CONTEXT"):
        return os.environ["DOCKER_CONTEXT"]
    try:
        proc = _run_captured(["docker", "context", "show"], timeout=5)
    except (subprocess.TimeoutExpired, DockerError):
        return None
    name = proc.stdout.strip()
    return name if proc.returncode == 0 and name else None


def remove_review_container(context: DockerContext, name: str) -> bool:
    """Remove a dead worker's exact container or confirm its absence on the daemon."""
    base = _base(context)
    try:
        removed = _run_captured([*base, "rm", "--force", name], timeout=5)
        if removed.returncode == 0:
            return True
        present = _run_captured([*base, "ps", "--all", "--quiet", "--filter", f"name=^/{name}$"], timeout=5)
        return present.returncode == 0 and not present.stdout.strip()
    except (subprocess.TimeoutExpired, DockerError, OSError):
        return False


def review_container_present(context: DockerContext, name: str) -> bool | None:
    """Return whether the exact container exists, or None when Docker cannot answer."""
    try:
        result = _run_captured([*_base(context), "ps", "--all", "--quiet", "--filter", f"name=^/{name}$"], timeout=5)
    except (subprocess.TimeoutExpired, DockerError, OSError):
        return None
    if result.returncode != 0:
        return None
    return bool(result.stdout.strip())


def settle_uncertain_create(context: DockerContext, name: str) -> bool:
    """Remove the old container or reserve its name against a late create on this daemon."""
    base = _base(context)
    try:
        listed = _run_captured(
            [
                *base,
                "ps",
                "--all",
                "--no-trunc",
                "--filter",
                f"name=^/{name}$",
                "--format",
                '{{.ID}} {{.Label "' + _CREATE_FENCE_LABEL + '"}}',
            ],
            timeout=5,
        )
        if listed.returncode != 0:
            return False
        current = listed.stdout.split()
        if current:
            if current[1:] == ["true"]:
                return True
            # Concurrent recovery can install a fence. Only remove the observed container ID.
            return _run_captured([*base, "rm", "--force", current[0]], timeout=5).returncode == 0

        # Docker arbitrates the unique name atomically. If the original create wins,
        # this command fails and the next recovery probe can remove the old container.
        # Never start or automatically remove this marker. It has no credentials or mounts.
        fenced = _run_captured(
            [
                *base,
                "create",
                "--pull=never",
                "--name",
                name,
                "--label",
                f"{_CREATE_FENCE_LABEL}=true",
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--entrypoint=/bin/false",
                IMAGE_TAG,
            ],
            timeout=5,
        )
        return fenced.returncode == 0
    except (subprocess.TimeoutExpired, DockerError, OSError):
        return False


@dataclass(frozen=True)
class FenceContainer:
    """A create-fence placeholder left on a daemon by recovery of an uncertain container create."""

    container_id: str
    name: str
    created: float


def _fence_created(value: str) -> float | None:
    """Docker prints CreatedAt as '2026-01-02 03:04:05 +0000 UTC'. None when it says something else."""
    try:
        return datetime.strptime(" ".join(value.split()[:3]), "%Y-%m-%d %H:%M:%S %z").timestamp()
    except ValueError:
        return None


def list_fence_containers(context: DockerContext) -> list[FenceContainer] | None:
    """Every never-started create-fence container on the daemon, or None when Docker cannot answer."""
    try:
        listed = _run_captured(
            [
                *_base(context),
                "ps",
                "--all",
                "--no-trunc",
                "--filter",
                f"label={_CREATE_FENCE_LABEL}=true",
                "--filter",
                "status=created",
                "--format",
                "{{.ID}}\t{{.Names}}\t{{.CreatedAt}}",
            ],
            timeout=30,
        )
    except (subprocess.TimeoutExpired, DockerError, OSError):
        return None
    if listed.returncode != 0:
        return None
    fences = []
    for line in listed.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) != 3 or not fields[0] or not fields[1]:
            continue
        created = _fence_created(fields[2])
        if created is not None:
            fences.append(FenceContainer(fields[0], fields[1], created))
    return fences


def remove_fence_container(context: DockerContext, fence: FenceContainer) -> bool:
    """Remove one listed fence by its exact ID. No --force, so a container that was started is refused."""
    try:
        removed = _run_captured([*_base(context), "container", "rm", fence.container_id], timeout=30)
    except (subprocess.TimeoutExpired, DockerError, OSError):
        return False
    return removed.returncode == 0

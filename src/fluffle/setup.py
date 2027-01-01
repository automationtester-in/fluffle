"""Get a machine ready to run Fluffle: settings folder, Git, a container runtime, and the runner image."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess  # nosec B404 - checks package availability and runs approved install and start commands
import sys
from collections.abc import Callable
from pathlib import Path

from fluffle import docker, gitenv
from fluffle.config import SETTINGS_FILE_NAME, legacy_settings
from fluffle.state import pid_alive

Which = Callable[[str], str | None]
Ask = Callable[[str], bool]

# The one onboarding path. README, `fluffle setup`, the `fluffle` home screen and the dashboard's first-run
# screen all name these commands; tests/test_onboarding_path.py keeps them in sync.
INSTALL_COMMAND = "uv tool install fluffle"
SETUP_COMMAND = "fluffle setup"
NEXT_STEP_COMMAND = "fluffle add <repo>"
REVIEW_COMMAND = "fluffle review <repo>"
DASHBOARD_COMMAND = "fluffle dash --serve --open"
ONBOARDING_STEPS = (INSTALL_COMMAND, SETUP_COMMAND, NEXT_STEP_COMMAND, REVIEW_COMMAND)

# Linux: docker.io from apt ships a systemd service; Podman from dnf needs no daemon, only its API socket.
DOCKER_SERVICE_START = ["sudo", "systemctl", "enable", "--now", "docker"]
DOCKER_UNIT_PATHS = (
    Path("/etc/systemd/system/docker.service"),
    Path("/usr/lib/systemd/system/docker.service"),
    Path("/lib/systemd/system/docker.service"),
)
PODMAN_SOCKET_START = ["systemctl", "--user", "enable", "--now", "podman.socket"]
DOCKER_GROUP_HINT = (
    "[INFO] On Linux, using Docker without sudo needs your user in the docker group: "
    "run `sudo usermod -aG docker $USER`, then log out and back in (or run `newgrp docker`) "
    "and run fluffle setup again. Members of the docker group have root-level access to this machine."
)


def git_install_command(platform: str = sys.platform, which: Which = shutil.which) -> list[str] | None:
    """The package-manager command that installs Git here, or None when there is no known one."""
    if platform == "darwin" and which("brew"):
        return ["brew", "install", "git"]
    if platform.startswith("linux") and which("apt-get"):
        return ["sudo", "apt-get", "install", "-y", "git"]
    if platform.startswith("linux") and which("dnf"):
        return ["sudo", "dnf", "install", "-y", "git"]
    if platform == "win32" and which("winget"):
        return ["winget", "install", "-e", "--id", "Git.Git"]
    return None


def apt_has_buildx(apt_cache: str) -> bool:
    """Check the local package index. Some apt releases ship docker.io without docker-buildx."""
    try:
        result = subprocess.run(  # nosec B603 - fixed read-only lookup with the system package manager
            [apt_cache, "policy", "docker-buildx"],
            env={**os.environ, "LC_ALL": "C"},
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    for line in result.stdout.splitlines():
        match line.split():
            case [b"Candidate:", version]:
                return result.returncode == 0 and version != b"(none)"
    return False


def runtime_install_command(platform: str = sys.platform, which: Which = shutil.which) -> list[str] | None:
    """The command that installs a Docker-compatible runtime and the docker CLI, or None."""
    if platform == "darwin" and which("brew"):
        # Colima is a free, scriptable Docker runtime for macOS; Docker Desktop also works.
        return ["brew", "install", "colima", "docker", "docker-buildx"]
    if platform.startswith("linux") and which("apt-get"):
        install = ["sudo", "apt-get", "install", "-y", "docker.io"]
        if (apt_cache := which("apt-cache")) and apt_has_buildx(apt_cache):
            install.append("docker-buildx")
        return install
    if platform.startswith("linux") and which("dnf"):
        # podman-docker provides a `docker` command backed by Podman.
        return ["sudo", "dnf", "install", "-y", "podman-docker"]
    if platform == "win32" and which("winget"):
        return ["winget", "install", "-e", "--id", "Docker.DockerDesktop"]
    return None


def docker_service_installed() -> bool:
    """True when a system docker.service unit exists. Docker Desktop for Linux has none; it runs per user."""
    return any(path.is_file() for path in DOCKER_UNIT_PATHS)


def runtime_start_command(platform: str = sys.platform, which: Which = shutil.which) -> list[str] | None:
    """The command that starts an installed runtime whose daemon is not running, or None."""
    if which("colima"):
        return ["colima", "start"]
    if platform.startswith("linux"):
        # Podman runs natively on Linux; `podman machine` exists only for macOS and Windows.
        if which("podman"):
            return list(PODMAN_SOCKET_START)
        if which("systemctl") and docker_service_installed():
            return list(DOCKER_SERVICE_START)
        return None
    if which("podman"):
        return ["podman", "machine", "start"]
    return None


def linux_start_after_install(install: list[str] | None) -> list[str] | None:
    """On Linux, the start command to show for an apt or dnf runtime install that has not run yet, or None."""
    if install is None:
        return None
    return list(DOCKER_SERVICE_START if "apt-get" in install else PODMAN_SOCKET_START)


def lima_home() -> Path:
    """Where Colima keeps its virtual machines: the first of its possible folders that holds disks."""
    home, places = Path.home(), []
    if chosen := os.environ.get("LIMA_HOME"):
        places.append(Path(chosen))
    if chosen := os.environ.get("COLIMA_HOME"):
        places.append(Path(chosen) / "_lima")
    places.append(home / ".colima" / "_lima")
    places.append(Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "colima" / "_lima")
    return next((place for place in places if (place / "_disks").is_dir()), home / ".colima" / "_lima")


def _vm_running(instance: Path) -> bool:
    """True when a process of this Lima virtual machine runs, or when that cannot be told."""
    for file in instance.glob("*.pid"):  # the host agent's, and one named after the kind of machine
        try:
            if pid_alive(int(file.read_text(encoding="ascii"))):
                return True
        except (OSError, ValueError, OverflowError):
            return True
    return False


def stale_disk_locks(home: Path) -> list[tuple[str, str]]:
    """(disk, virtual machine) for every disk that Lima marks as in use by a machine with no running process.

    Lima leaves this mark behind when the machine is killed, and may then refuse to start it.
    """
    found = []
    for mark in sorted(home.glob("_disks/*/in_use_by")):
        try:
            instance = mark.parent / os.readlink(mark)
        except OSError:
            continue
        if not _vm_running(instance):
            found.append((mark.parent.name, instance.name))
    return found


def run_setup(
    *,
    home: Path,
    settings_path: Path | None = None,
    context: str | None,
    source_dir: Path,
    image: str,
    check_only: bool,
    ask: Ask,
    which: Which = shutil.which,
    platform: str = sys.platform,
    out: Callable[[str], None] = print,
) -> bool:
    """Check each requirement, offer the fix, and return True when Fluffle is ready to review."""
    ready = True

    def offer(problem: str, command: list[str] | None, manual: str) -> bool:
        nonlocal ready
        if command is None:
            out(f"[FAIL] {problem}. {manual}")
            ready = False
            return False
        shown = " ".join(command)
        if check_only or not ask(f"{problem}. Run `{shown}` now?"):
            out(f"[FAIL] {problem}. Run: {shown}")
            ready = False
            return False
        # The command comes from the fixed lists above, never from user input.
        try:
            result = subprocess.run(command, check=False)  # nosec B603
        except OSError as exc:
            executable = command[0]
            out(f"[FAIL] Could not start {executable}: {exc}. Install it manually, then run fluffle setup again.")
            ready = False
            return False
        if result.returncode != 0:
            out(f"[FAIL] `{shown}` did not finish successfully.")
            ready = False
            return False
        return True

    settings = settings_path or home / SETTINGS_FILE_NAME
    out(f"[INFO] settings file in use: {settings}")

    if home.is_dir():
        out(f"[PASS] settings folder: {home}")
    elif check_only:
        out(f"[FAIL] settings folder {home} does not exist yet. Run: fluffle setup")
        ready = False
    else:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        out(f"[PASS] created settings folder: {home}")

    if which("git"):
        out("[PASS] Git")
    elif offer("Git is not installed", git_install_command(platform, which), "Install Git from https://git-scm.com/"):
        if which("git"):
            out("[PASS] Git installed")
        else:
            out(
                "[FAIL] Git was installed, but this terminal cannot find it yet. "
                "Open a new terminal and run: fluffle setup"
            )
            ready = False

    if which("git"):
        version = gitenv.git_version()
        if version is None or version < gitenv.MINIMUM_GIT_VERSION:
            found = "an unknown version" if version is None else ".".join(map(str, version))
            out(
                f"[FAIL] Git is {found}; Fluffle needs Git {gitenv.MINIMUM_GIT_TEXT} or later to ignore "
                "programs named by a checkout's Git config. Update Git, then run: fluffle setup"
            )
            ready = False

    linux = platform.startswith("linux")
    if which("docker"):
        out("[PASS] docker command")
    else:
        install = runtime_install_command(platform, which)
        if offer(
            "No docker command was found", install, "Install Docker Desktop, Colima, or Podman with its docker command."
        ):
            out("[PASS] container runtime installed")
            if not which("docker"):
                out("[FAIL] docker is still not on PATH. Open a new terminal, then run: fluffle setup")
                return False
        elif linux and (start := linux_start_after_install(install)):
            out(f"[INFO] After installing, start it: {' '.join(start)}")
            if start == DOCKER_SERVICE_START:
                out(DOCKER_GROUP_HINT)

    if not which("docker"):
        return False
    running, detail = docker.check_daemon(context)
    # Permission denied on Linux means the daemon is up but this user is not in the docker group yet.
    denied = linux and "permission denied" in detail.lower()
    if not running and denied:
        out(f"[FAIL] The Docker daemon refused this user ({detail}).")
    elif not running and offer(
        f"The Docker daemon is not reachable ({detail})",
        runtime_start_command(platform, which),
        "Start Docker Desktop, Colima, or Podman, then run fluffle setup again.",
    ):
        running, detail = docker.check_daemon(context)
        if not running:
            out(f"[FAIL] The Docker daemon is still not reachable: {detail}")
            ready = False
    if running:
        out(f"[PASS] Docker daemon {detail}")
    elif which("colima"):
        for disk, machine in stale_disk_locks(lima_home()):
            out(
                f"[INFO] Disk '{disk}' is marked as in use by the Colima machine '{machine}', but no process of that "
                f"machine is running. Fluffle does not remove this mark. If Colima says the disk is in use, check with "
                f"`colima list` that the machine is stopped, then run: "
                f"LIMA_HOME={shlex.quote(str(lima_home()))} limactl disk unlock {shlex.quote(disk)}"
            )
    if linux and not running and not which("podman"):
        # Podman runs rootless and needs no group; Docker needs one for a user who is not root.
        out(DOCKER_GROUP_HINT)

    if settings.is_file():
        out(f"[PASS] settings file: {settings}")
    elif legacy_settings(settings) is None:
        out(f"[INFO] No settings file yet. Run `{NEXT_STEP_COMMAND}` to create it and add your first repository.")

    if running and not check_only:
        docker.build_image(context, image, source_dir)
        out(f"[PASS] runner image {image} is built")
    return ready and running

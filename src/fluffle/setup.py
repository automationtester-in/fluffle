"""Get a machine ready to run Fluffle: settings folder, Git, a container runtime, and the runner image."""

from __future__ import annotations

import shutil
import subprocess  # nosec B404 - runs only install and start commands the person approved
import sys
from collections.abc import Callable
from pathlib import Path

from fluffle import docker

Which = Callable[[str], str | None]
Ask = Callable[[str], bool]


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


def runtime_install_command(platform: str = sys.platform, which: Which = shutil.which) -> list[str] | None:
    """The command that installs a Docker-compatible runtime and the docker CLI, or None."""
    if platform == "darwin" and which("brew"):
        # Colima is a free, scriptable Docker runtime for macOS; Docker Desktop also works.
        return ["brew", "install", "colima", "docker"]
    if platform.startswith("linux") and which("apt-get"):
        return ["sudo", "apt-get", "install", "-y", "docker.io"]
    if platform.startswith("linux") and which("dnf"):
        # podman-docker provides a `docker` command backed by Podman.
        return ["sudo", "dnf", "install", "-y", "podman-docker"]
    if platform == "win32" and which("winget"):
        return ["winget", "install", "-e", "--id", "Docker.DockerDesktop"]
    return None


def runtime_start_command(which: Which = shutil.which) -> list[str] | None:
    """The command that starts an installed runtime whose daemon is not running, or None."""
    if which("colima"):
        return ["colima", "start"]
    if which("podman"):
        return ["podman", "machine", "start"]
    return None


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

    settings = settings_path or home / "profiles.conf"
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

    if which("docker"):
        out("[PASS] docker command")
    elif offer(
        "No docker command was found",
        runtime_install_command(platform, which),
        "Install Docker Desktop, Colima, or Podman with its docker command.",
    ):
        out("[PASS] container runtime installed")
        if not which("docker"):
            out("[FAIL] docker is still not on PATH. Open a new terminal, then run: fluffle setup")
            return False

    if not which("docker"):
        return False
    running, detail = docker.check_daemon(context)
    if not running and offer(
        f"The Docker daemon is not reachable ({detail})",
        runtime_start_command(which),
        "Start Docker Desktop, Colima, or Podman, then run fluffle setup again.",
    ):
        running, detail = docker.check_daemon(context)
        if not running:
            out(f"[FAIL] The Docker daemon is still not reachable: {detail}")
            ready = False
    if running:
        out(f"[PASS] Docker daemon {detail}")

    if settings.is_file():
        out(f"[PASS] settings file: {settings}")
    else:
        out("[INFO] No profiles.conf yet. Run `fluffle add <repository>` to create it and add your first repository.")

    if running and not check_only:
        docker.build_image(context, image, source_dir)
        out(f"[PASS] runner image {image} is built")
    return ready and running

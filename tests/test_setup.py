"""The setup checks: install and start commands per platform, and run_setup with every dependency faked.

Nothing here runs Docker, Git, a package manager or a shell. subprocess.run, docker.check_daemon and
docker.build_image are patched, and the settings folder is a temporary directory.
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fluffle import setup


def tools(*names: str) -> Callable[[str], str | None]:
    """A which() that finds only the named commands."""
    found = frozenset(names)
    return lambda name: f"/usr/bin/{name}" if name in found else None


class GitInstallCommandTests(unittest.TestCase):
    def test_macos_uses_homebrew(self) -> None:
        self.assertEqual(setup.git_install_command("darwin", tools("brew")), ["brew", "install", "git"])

    def test_linux_uses_apt_get(self) -> None:
        self.assertEqual(
            setup.git_install_command("linux", tools("apt-get")),
            ["sudo", "apt-get", "install", "-y", "git"],
        )

    def test_linux_uses_dnf_when_apt_get_is_missing(self) -> None:
        self.assertEqual(
            setup.git_install_command("linux", tools("dnf")),
            ["sudo", "dnf", "install", "-y", "git"],
        )

    def test_linux_prefers_apt_get_when_both_exist(self) -> None:
        self.assertEqual(
            setup.git_install_command("linux", tools("apt-get", "dnf")),
            ["sudo", "apt-get", "install", "-y", "git"],
        )

    def test_windows_uses_winget(self) -> None:
        self.assertEqual(
            setup.git_install_command("win32", tools("winget")),
            ["winget", "install", "-e", "--id", "Git.Git"],
        )

    def test_no_known_package_manager_gives_none(self) -> None:
        self.assertIsNone(setup.git_install_command("darwin", tools()))
        self.assertIsNone(setup.git_install_command("linux", tools()))
        self.assertIsNone(setup.git_install_command("win32", tools()))

    def test_unknown_platform_gives_none_even_when_tools_exist(self) -> None:
        self.assertIsNone(setup.git_install_command("freebsd", tools("brew", "apt-get", "dnf", "winget")))


class RuntimeInstallCommandTests(unittest.TestCase):
    def test_macos_installs_colima_and_docker_with_homebrew(self) -> None:
        self.assertEqual(
            setup.runtime_install_command("darwin", tools("brew")),
            ["brew", "install", "colima", "docker", "docker-buildx"],
        )

    def test_linux_installs_docker_io_with_apt_get(self) -> None:
        self.assertEqual(
            setup.runtime_install_command("linux", tools("apt-get")),
            ["sudo", "apt-get", "install", "-y", "docker.io"],
        )

    def test_apt_offers_buildx_only_with_an_install_candidate(self) -> None:
        base = ["sudo", "apt-get", "install", "-y", "docker.io"]
        for status, output, expected in (
            (0, b"docker-buildx:\n  Candidate: 1:0.20.1-1\n", [*base, "docker-buildx"]),
            (0, b"  Candidate: (none)\n", base),
            (0, b"  Candidate: \n", base),
            (0, b"", base),
            (1, b"  Candidate: 1.0\n", base),
        ):
            with self.subTest(output=output), mock.patch("fluffle.setup.subprocess.run") as run:
                run.return_value = subprocess.CompletedProcess([], status, output)
                self.assertEqual(setup.runtime_install_command("linux", tools("apt-get", "apt-cache")), expected)
                self.assertEqual(run.call_args.args[0], ["/usr/bin/apt-cache", "policy", "docker-buildx"])
                self.assertEqual(run.call_args.kwargs["env"]["LC_ALL"], "C")

    def test_failed_apt_lookup_preserves_the_docker_install(self) -> None:
        for error in (OSError(), subprocess.TimeoutExpired("apt-cache", 5)):
            with self.subTest(error=error), mock.patch("fluffle.setup.subprocess.run", side_effect=error):
                self.assertEqual(
                    setup.runtime_install_command("linux", tools("apt-get", "apt-cache")),
                    ["sudo", "apt-get", "install", "-y", "docker.io"],
                )

    def test_linux_installs_podman_docker_with_dnf(self) -> None:
        self.assertEqual(
            setup.runtime_install_command("linux", tools("dnf")),
            ["sudo", "dnf", "install", "-y", "podman-docker"],
        )

    def test_windows_installs_docker_desktop_with_winget(self) -> None:
        self.assertEqual(
            setup.runtime_install_command("win32", tools("winget")),
            ["winget", "install", "-e", "--id", "Docker.DockerDesktop"],
        )

    def test_no_known_package_manager_gives_none(self) -> None:
        self.assertIsNone(setup.runtime_install_command("darwin", tools()))
        self.assertIsNone(setup.runtime_install_command("linux", tools()))
        self.assertIsNone(setup.runtime_install_command("win32", tools()))

    def test_unknown_platform_gives_none(self) -> None:
        self.assertIsNone(setup.runtime_install_command("freebsd", tools("brew", "apt-get")))


class RuntimeStartCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch("fluffle.setup.docker_service_installed", return_value=True)
        self.service_installed = patcher.start()
        self.addCleanup(patcher.stop)

    def test_colima_is_started_when_present(self) -> None:
        self.assertEqual(setup.runtime_start_command("darwin", tools("colima")), ["colima", "start"])

    def test_colima_is_preferred_over_podman(self) -> None:
        self.assertEqual(setup.runtime_start_command("darwin", tools("colima", "podman")), ["colima", "start"])

    def test_podman_machine_is_started_when_colima_is_missing(self) -> None:
        self.assertEqual(setup.runtime_start_command("darwin", tools("podman")), ["podman", "machine", "start"])

    def test_no_runtime_gives_none(self) -> None:
        self.assertIsNone(setup.runtime_start_command("darwin", tools()))

    def test_linux_docker_is_started_with_systemd(self) -> None:
        self.assertEqual(
            setup.runtime_start_command("linux", tools("systemctl")),
            ["sudo", "systemctl", "enable", "--now", "docker"],
        )

    def test_linux_podman_starts_its_socket_and_never_a_machine(self) -> None:
        command = setup.runtime_start_command("linux", tools("podman", "systemctl"))
        self.assertEqual(command, ["systemctl", "--user", "enable", "--now", "podman.socket"])
        self.assertNotIn("machine", command)

    def test_linux_without_a_docker_service_unit_gives_none(self) -> None:
        # Docker Desktop for Linux runs as a user service; `sudo systemctl ... docker` would fail there.
        self.service_installed.return_value = False
        self.assertIsNone(setup.runtime_start_command("linux", tools("systemctl")))

    def test_linux_without_systemd_gives_none(self) -> None:
        self.assertIsNone(setup.runtime_start_command("linux", tools()))

    def test_returned_commands_are_copies(self) -> None:
        setup.runtime_start_command("linux", tools("systemctl")).append("changed")
        self.assertEqual(setup.DOCKER_SERVICE_START, ["sudo", "systemctl", "enable", "--now", "docker"])


class LimaHomeTests(unittest.TestCase):
    def test_the_first_colima_folder_that_holds_disks_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            chosen = {
                "LIMA_HOME": str(home / "vms"),
                "COLIMA_HOME": str(home / "srv"),
                "XDG_CONFIG_HOME": str(home / "xdg"),
            }

            def found(**environment: str) -> str:
                with mock.patch.dict(setup.os.environ, environment, clear=True):
                    return setup.lima_home().relative_to(home).as_posix()

            with mock.patch.object(setup.Path, "home", return_value=home):
                self.assertEqual(found(**chosen), ".colima/_lima")  # nothing exists yet
                # From the last choice to the first: each new folder takes over from the ones after it.
                (home / ".config" / "colima" / "_lima" / "_disks").mkdir(parents=True)
                self.assertEqual(found(), ".config/colima/_lima")
                for folder in ("xdg/colima/_lima", ".colima/_lima", "srv/_lima", "vms"):
                    (home / folder / "_disks").mkdir(parents=True)
                    self.assertEqual(found(**chosen), folder)


class DockerServiceInstalledTests(unittest.TestCase):
    def test_finds_a_unit_file_in_any_known_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            unit = Path(tmp) / "docker.service"
            missing = Path(tmp) / "missing.service"
            with mock.patch.object(setup, "DOCKER_UNIT_PATHS", (missing, unit)):
                self.assertFalse(setup.docker_service_installed())
                unit.write_text("[Unit]\n", encoding="utf-8")
                self.assertTrue(setup.docker_service_installed())


class LinuxStartAfterInstallTests(unittest.TestCase):
    def test_apt_docker_io_is_started_with_systemd(self) -> None:
        install = setup.runtime_install_command("linux", tools("apt-get"))
        self.assertEqual(setup.linux_start_after_install(install), ["sudo", "systemctl", "enable", "--now", "docker"])

    def test_dnf_podman_docker_starts_the_podman_socket(self) -> None:
        install = setup.runtime_install_command("linux", tools("dnf"))
        self.assertEqual(
            setup.linux_start_after_install(install), ["systemctl", "--user", "enable", "--now", "podman.socket"]
        )

    def test_no_install_command_gives_none(self) -> None:
        self.assertIsNone(setup.linux_start_after_install(None))


class RunSetupTests(unittest.TestCase):
    IMAGE = "runner-example:test"

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base / "fluffle"
        self.home.mkdir()
        self.source = self.base / "image"
        self.lines: list[str] = []
        self.asked: list[str] = []
        self.answer = True

        self.subprocess_run = self._patch("fluffle.setup.subprocess.run", return_value=_done(0))
        self.check_daemon = self._patch("fluffle.setup.docker.check_daemon", return_value=(True, "29.0"))
        self.build_image = self._patch("fluffle.setup.docker.build_image", return_value=None)
        self.service_installed = self._patch("fluffle.setup.docker_service_installed", return_value=True)
        self.git_version = self._patch("fluffle.setup.gitenv.git_version", return_value=(2, 53))
        self._patch("fluffle.setup.lima_home", return_value=self.base / "no-lima")

    def _patch(self, target: str, **kwargs: object) -> mock.MagicMock:
        patcher = mock.patch(target, **kwargs)
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def ask(self, question: str) -> bool:
        self.asked.append(question)
        return self.answer

    def run_setup(
        self,
        *,
        which: Callable[[str], str | None] | None = None,
        platform: str = "linux",
        check_only: bool = False,
        context: str | None = None,
        home: Path | None = None,
        settings_path: Path | None = None,
    ) -> bool:
        return setup.run_setup(
            home=home or self.home,
            settings_path=settings_path,
            context=context,
            source_dir=self.source,
            image=self.IMAGE,
            check_only=check_only,
            ask=self.ask,
            which=which or tools("git", "docker"),
            platform=platform,
            out=self.lines.append,
        )

    def assertLine(self, text: str) -> None:
        self.assertIn(text, self.lines)

    # Settings folder

    def test_existing_settings_folder_passes(self) -> None:
        self.assertTrue(self.run_setup())
        self.assertLine(f"[PASS] settings folder: {self.home}")

    def test_missing_settings_folder_is_created(self) -> None:
        new_home = self.base / "created" / "fluffle"
        self.assertTrue(self.run_setup(home=new_home))
        self.assertTrue(new_home.is_dir())
        self.assertLine(f"[PASS] created settings folder: {new_home}")

    def test_missing_settings_folder_fails_in_check_mode_and_is_not_created(self) -> None:
        new_home = self.base / "missing"
        self.assertFalse(self.run_setup(home=new_home, check_only=True))
        self.assertFalse(new_home.exists())
        self.assertLine(f"[FAIL] settings folder {new_home} does not exist yet. Run: fluffle setup")

    # Git

    def test_present_git_passes_without_asking(self) -> None:
        self.run_setup()
        self.assertLine("[PASS] Git")
        self.assertEqual(self.asked, [])
        self.subprocess_run.assert_not_called()

    def test_old_or_unreadable_git_version_fails(self) -> None:
        for version, found in (((2, 30), "2.30"), (None, "an unknown version")):
            with self.subTest(version=version):
                self.lines.clear()
                self.git_version.return_value = version
                self.assertFalse(self.run_setup())
                self.assertLine(
                    f"[FAIL] Git is {found}; Fluffle needs Git 2.31 or later to ignore programs named by a "
                    "checkout's Git config. Update Git, then run: fluffle setup"
                )

    def test_missing_git_is_installed_with_the_approved_command(self) -> None:
        installed: list[bool] = []
        base = tools("brew", "docker", "colima")

        def which(name: str) -> str | None:
            if name == "git":
                return "/usr/bin/git" if installed else None
            return base(name)

        self.subprocess_run.side_effect = lambda *args, **kwargs: (
            installed.append(True) or SimpleNamespace(returncode=0)
        )
        self.assertTrue(self.run_setup(which=which, platform="darwin"))
        self.assertEqual(self.asked, ["Git is not installed. Run `brew install git` now?"])
        self.subprocess_run.assert_called_once_with(["brew", "install", "git"], check=False)
        self.assertLine("[PASS] Git installed")

    def test_git_still_missing_after_install_fails_and_says_to_open_a_new_terminal(self) -> None:
        self.subprocess_run.return_value = SimpleNamespace(returncode=0)
        self.assertFalse(self.run_setup(which=tools("brew", "docker", "colima"), platform="darwin"))
        self.assertLine(
            "[FAIL] Git was installed, but this terminal cannot find it yet. Open a new terminal and run: fluffle setup"
        )

    def test_missing_git_declined_fails_with_the_command_to_run(self) -> None:
        self.answer = False
        self.assertFalse(self.run_setup(which=tools("brew", "docker"), platform="darwin"))
        self.subprocess_run.assert_not_called()
        self.assertLine("[FAIL] Git is not installed. Run: brew install git")

    def test_missing_git_without_a_package_manager_says_where_to_get_it(self) -> None:
        self.assertFalse(self.run_setup(which=tools("docker"), platform="darwin"))
        self.assertEqual(self.asked, [])
        self.subprocess_run.assert_not_called()
        self.assertLine("[FAIL] Git is not installed. Install Git from https://git-scm.com/")

    def test_missing_git_in_check_mode_reports_without_installing(self) -> None:
        self.assertFalse(self.run_setup(which=tools("brew", "docker"), platform="darwin", check_only=True))
        self.assertEqual(self.asked, [])
        self.subprocess_run.assert_not_called()
        self.assertLine("[FAIL] Git is not installed. Run: brew install git")

    def test_git_install_that_exits_non_zero_fails(self) -> None:
        self.subprocess_run.return_value = _done(1)
        self.assertFalse(self.run_setup(which=tools("brew", "docker"), platform="darwin"))
        self.assertLine("[FAIL] `brew install git` did not finish successfully.")

    def test_approved_install_with_missing_executable_gives_manual_next_step(self) -> None:
        self.subprocess_run.side_effect = FileNotFoundError("sudo")
        self.assertFalse(self.run_setup(which=tools("apt-get", "docker"), platform="linux"))
        self.assertLine("[FAIL] Could not start sudo: sudo. Install it manually, then run fluffle setup again.")

    # Docker CLI

    def test_check_reports_selected_settings_even_without_docker(self) -> None:
        selected = self.home / "custom.toml"
        self.assertFalse(self.run_setup(which=tools("git"), check_only=True, settings_path=selected))
        self.assertLine(f"[INFO] settings file in use: {selected}")
        self.check_daemon.assert_not_called()

    def test_present_docker_command_passes(self) -> None:
        self.run_setup()
        self.assertLine("[PASS] docker command")

    def test_missing_docker_is_installed_and_setup_stops_because_the_command_is_still_missing(self) -> None:
        self.assertFalse(self.run_setup(which=tools("git", "brew"), platform="darwin"))
        self.assertEqual(
            self.asked, ["No docker command was found. Run `brew install colima docker docker-buildx` now?"]
        )
        self.subprocess_run.assert_called_once_with(
            ["brew", "install", "colima", "docker", "docker-buildx"], check=False
        )
        self.assertLine("[PASS] container runtime installed")
        self.assertLine(f"[INFO] settings file in use: {self.home / 'config.toml'}")
        self.assertLine("[FAIL] docker is still not on PATH. Open a new terminal, then run: fluffle setup")
        self.check_daemon.assert_not_called()
        self.build_image.assert_not_called()

    def test_setup_continues_when_installed_docker_becomes_available(self) -> None:
        base_which = tools("git", "brew")
        docker_checks = 0

        def which_after_install(name: str) -> str | None:
            nonlocal docker_checks
            if name == "docker":
                docker_checks += 1
                return "/usr/bin/docker" if docker_checks > 1 else None
            return base_which(name)

        self.assertTrue(self.run_setup(which=which_after_install, platform="darwin"))
        self.assertLine("[PASS] container runtime installed")
        self.check_daemon.assert_called_once()

    def test_missing_docker_without_a_package_manager_returns_false_early(self) -> None:
        self.assertFalse(self.run_setup(which=tools("git"), platform="linux"))
        self.assertEqual(self.asked, [])
        self.assertLine(
            "[FAIL] No docker command was found. Install Docker Desktop, Colima, or Podman with its docker command."
        )
        self.check_daemon.assert_not_called()
        self.build_image.assert_not_called()

    def test_missing_docker_declined_fails_with_the_command_to_run(self) -> None:
        self.answer = False
        self.assertFalse(self.run_setup(which=tools("git", "apt-get"), platform="linux"))
        self.subprocess_run.assert_not_called()
        self.assertLine("[FAIL] No docker command was found. Run: sudo apt-get install -y docker.io")
        self.check_daemon.assert_not_called()

    def test_missing_docker_in_check_mode_reports_without_installing(self) -> None:
        self.assertFalse(self.run_setup(which=tools("git", "dnf"), platform="linux", check_only=True))
        self.subprocess_run.assert_not_called()
        self.assertLine("[FAIL] No docker command was found. Run: sudo dnf install -y podman-docker")

    def test_docker_install_that_exits_non_zero_fails(self) -> None:
        self.subprocess_run.return_value = _done(100)
        self.assertFalse(self.run_setup(which=tools("git", "winget"), platform="win32"))
        self.assertLine("[FAIL] `winget install -e --id Docker.DockerDesktop` did not finish successfully.")
        self.check_daemon.assert_not_called()

    # Docker daemon

    def test_running_daemon_passes_and_the_image_is_built(self) -> None:
        self.assertTrue(self.run_setup(context="example-context"))
        self.assertLine("[PASS] Docker daemon 29.0")
        self.check_daemon.assert_called_once_with("example-context")
        self.build_image.assert_called_once_with("example-context", self.IMAGE, self.source)
        self.assertLine(f"[PASS] runner image {self.IMAGE} is built")

    def test_daemon_down_is_started_and_recovers(self) -> None:
        self.check_daemon.side_effect = [(False, "Cannot connect"), (True, "29.0")]
        self.assertTrue(self.run_setup(which=tools("git", "docker", "colima")))
        self.assertEqual(
            self.asked,
            ["The Docker daemon is not reachable (Cannot connect). Run `colima start` now?"],
        )
        self.subprocess_run.assert_called_once_with(["colima", "start"], check=False)
        self.assertEqual(self.check_daemon.call_count, 2)
        self.assertLine("[PASS] Docker daemon 29.0")
        self.build_image.assert_called_once()

    def test_daemon_still_down_after_start_fails(self) -> None:
        self.check_daemon.side_effect = [(False, "down"), (False, "still down")]
        self.assertFalse(self.run_setup(which=tools("git", "docker", "podman"), platform="darwin"))
        self.subprocess_run.assert_called_once_with(["podman", "machine", "start"], check=False)
        self.assertLine("[FAIL] The Docker daemon is still not reachable: still down")
        self.assertNotIn("[PASS] Docker daemon 29.0", self.lines)
        self.build_image.assert_not_called()

    def test_daemon_down_and_start_declined_fails_with_the_command_to_run(self) -> None:
        self.answer = False
        self.check_daemon.return_value = (False, "down")
        self.assertFalse(self.run_setup(which=tools("git", "docker", "colima")))
        self.subprocess_run.assert_not_called()
        self.assertEqual(self.check_daemon.call_count, 1)
        self.assertLine("[FAIL] The Docker daemon is not reachable (down). Run: colima start")
        self.build_image.assert_not_called()

    def test_daemon_down_without_a_start_command_gives_manual_steps(self) -> None:
        self.check_daemon.return_value = (False, "down")
        self.assertFalse(self.run_setup(which=tools("git", "docker")))
        self.assertEqual(self.asked, [])
        self.subprocess_run.assert_not_called()
        self.assertLine(
            "[FAIL] The Docker daemon is not reachable (down). "
            "Start Docker Desktop, Colima, or Podman, then run fluffle setup again."
        )
        self.build_image.assert_not_called()

    def test_daemon_down_and_start_command_fails_does_not_recheck(self) -> None:
        self.check_daemon.return_value = (False, "down")
        self.subprocess_run.return_value = _done(1)
        self.assertFalse(self.run_setup(which=tools("git", "docker", "colima")))
        self.assertEqual(self.check_daemon.call_count, 1)
        self.assertLine("[FAIL] `colima start` did not finish successfully.")
        self.build_image.assert_not_called()

    def test_a_stale_colima_disk_mark_is_explained_and_left_alone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "with space" / "_lima"
            for machine in ("killed", "running", "krunkit", "unclear"):
                (home / "_disks" / machine).mkdir(parents=True)
                (home / machine).mkdir()
                try:
                    (home / "_disks" / machine / "in_use_by").symlink_to(home / machine, target_is_directory=True)
                except OSError as exc:
                    self.skipTest(f"this system cannot create the test symlink: {exc}")
            (home / "_disks" / "odd").mkdir()
            (home / "_disks" / "odd" / "in_use_by").write_text("not a link", encoding="utf-8")
            (home / "killed" / "vz.pid").write_text("111\n", encoding="ascii")
            (home / "running" / "ha.pid").write_text("222\n", encoding="ascii")
            (home / "krunkit" / "krunkit.pid").write_text("222\n", encoding="ascii")
            (home / "unclear" / "ha.pid").write_text("no number", encoding="ascii")
            self.check_daemon.return_value = (False, "down")
            with (
                mock.patch.object(setup, "lima_home", return_value=home),
                mock.patch.object(setup, "pid_alive", side_effect=lambda pid: pid == 222),
            ):
                self.assertEqual(setup.stale_disk_locks(home), [("killed", "killed")])
                self.assertFalse(self.run_setup(which=tools("git", "docker", "colima"), check_only=True))
            told = [line for line in self.lines if "marked as in use" in line]
            self.assertEqual(len(told), 1)
            self.assertIn("Disk 'killed'", told[0])
            self.assertIn("limactl disk unlock killed", told[0])
            self.assertIn(f"LIMA_HOME='{home}'", told[0])
            self.assertTrue((home / "_disks" / "killed" / "in_use_by").is_symlink())
            self.subprocess_run.assert_not_called()

    def test_daemon_down_in_check_mode_reports_the_start_command(self) -> None:
        self.check_daemon.return_value = (False, "down")
        self.assertFalse(self.run_setup(which=tools("git", "docker", "colima"), check_only=True))
        self.subprocess_run.assert_not_called()
        self.assertLine("[FAIL] The Docker daemon is not reachable (down). Run: colima start")
        self.build_image.assert_not_called()

    # Linux runtime: start the daemon after apt or dnf, explain the docker group, never `podman machine`

    def _after_install(self, *found: str) -> Callable[[str], str | None]:
        """A which() where docker (and anything in found) appears once the install command has run."""
        before = tools("git", *[name for name in found if name in {"apt-get", "dnf", "systemctl"}])
        after = tools("git", "docker", *found)
        return lambda name: (after if self.subprocess_run.called else before)(name)

    def test_apt_install_then_starts_the_docker_service(self) -> None:
        self.check_daemon.side_effect = [(False, "Cannot connect to the Docker daemon"), (True, "29.0")]
        self.assertTrue(self.run_setup(which=self._after_install("apt-get", "systemctl")))
        self.assertEqual(
            self.asked,
            [
                "No docker command was found. Run `sudo apt-get install -y docker.io` now?",
                "The Docker daemon is not reachable (Cannot connect to the Docker daemon). "
                "Run `sudo systemctl enable --now docker` now?",
            ],
        )
        self.assertEqual(
            self.subprocess_run.call_args_list,
            [
                mock.call(["sudo", "apt-get", "install", "-y", "docker.io"], check=False),
                mock.call(["sudo", "systemctl", "enable", "--now", "docker"], check=False),
            ],
        )
        self.assertLine("[PASS] Docker daemon 29.0")
        self.assertNotIn(setup.DOCKER_GROUP_HINT, self.lines)

    def test_apt_install_with_permission_denied_explains_the_docker_group(self) -> None:
        denied = "permission denied while trying to connect to the Docker daemon socket"
        self.check_daemon.return_value = (False, denied)
        self.assertFalse(self.run_setup(which=self._after_install("apt-get", "systemctl")))
        self.subprocess_run.assert_called_once_with(["sudo", "apt-get", "install", "-y", "docker.io"], check=False)
        self.assertEqual(len(self.asked), 1)
        self.assertLine(f"[FAIL] The Docker daemon refused this user ({denied}).")
        self.assertLine(setup.DOCKER_GROUP_HINT)
        self.assertIn("sudo usermod -aG docker $USER", setup.DOCKER_GROUP_HINT)
        self.assertIn("newgrp docker", setup.DOCKER_GROUP_HINT)
        self.assertIn("log out and back in", setup.DOCKER_GROUP_HINT)
        self.build_image.assert_not_called()

    def test_linux_without_a_docker_service_unit_gives_manual_steps(self) -> None:
        self.service_installed.return_value = False
        self.check_daemon.return_value = (False, "down")
        self.assertFalse(self.run_setup(which=tools("git", "docker", "systemctl")))
        self.assertEqual(self.asked, [])
        self.subprocess_run.assert_not_called()
        self.assertLine(
            "[FAIL] The Docker daemon is not reachable (down). "
            "Start Docker Desktop, Colima, or Podman, then run fluffle setup again."
        )

    def test_linux_daemon_still_down_after_start_explains_the_docker_group(self) -> None:
        self.check_daemon.side_effect = [(False, "down"), (False, "still down")]
        self.assertFalse(self.run_setup(which=tools("git", "docker", "systemctl")))
        self.subprocess_run.assert_called_once_with(["sudo", "systemctl", "enable", "--now", "docker"], check=False)
        self.assertEqual(self.lines.count(setup.DOCKER_GROUP_HINT), 1)

    def test_dnf_install_then_starts_the_podman_socket_without_a_machine_or_group(self) -> None:
        self.check_daemon.side_effect = [(False, "down"), (True, "5.0")]
        self.assertTrue(self.run_setup(which=self._after_install("dnf", "podman", "systemctl")))
        self.assertEqual(
            self.subprocess_run.call_args_list,
            [
                mock.call(["sudo", "dnf", "install", "-y", "podman-docker"], check=False),
                mock.call(["systemctl", "--user", "enable", "--now", "podman.socket"], check=False),
            ],
        )
        self.assertFalse(any("podman machine" in line for line in [*self.asked, *self.lines]))
        self.assertNotIn(setup.DOCKER_GROUP_HINT, self.lines)

    def test_linux_podman_still_down_gives_no_docker_group_hint(self) -> None:
        self.check_daemon.return_value = (False, "down")
        self.assertFalse(self.run_setup(which=tools("git", "docker", "podman"), check_only=True))
        self.assertLine(
            "[FAIL] The Docker daemon is not reachable (down). Run: systemctl --user enable --now podman.socket"
        )
        self.assertNotIn(setup.DOCKER_GROUP_HINT, self.lines)

    def test_declined_apt_install_prints_the_start_command_and_the_docker_group(self) -> None:
        self.answer = False
        self.assertFalse(self.run_setup(which=tools("git", "apt-get")))
        self.assertLine("[INFO] After installing, start it: sudo systemctl enable --now docker")
        self.assertLine(setup.DOCKER_GROUP_HINT)

    def test_dnf_check_mode_prints_the_podman_socket_and_no_docker_group(self) -> None:
        self.assertFalse(self.run_setup(which=tools("git", "dnf"), check_only=True))
        self.assertLine("[INFO] After installing, start it: systemctl --user enable --now podman.socket")
        self.assertNotIn(setup.DOCKER_GROUP_HINT, self.lines)

    def test_declined_install_off_linux_has_no_linux_steps(self) -> None:
        self.answer = False
        self.assertFalse(self.run_setup(which=tools("git", "brew"), platform="darwin"))
        self.assertFalse(any(line.startswith("[INFO] After installing") for line in self.lines))
        self.assertNotIn(setup.DOCKER_GROUP_HINT, self.lines)

    def test_permission_denied_off_linux_offers_the_start_command(self) -> None:
        self.check_daemon.side_effect = [(False, "permission denied"), (True, "29.0")]
        self.assertTrue(self.run_setup(which=tools("git", "docker", "colima"), platform="darwin"))
        self.subprocess_run.assert_called_once_with(["colima", "start"], check=False)

    def test_running_linux_daemon_gives_no_docker_group_hint(self) -> None:
        self.assertTrue(self.run_setup())
        self.assertNotIn(setup.DOCKER_GROUP_HINT, self.lines)

    # config.toml

    def test_present_settings_file_is_reported(self) -> None:
        (self.home / "config.toml").write_text('root = "/tmp/example"\n', encoding="utf-8")
        self.run_setup()
        self.assertLine(f"[PASS] settings file: {self.home / 'config.toml'}")

    def test_selected_settings_file_is_reported(self) -> None:
        selected = self.home.parent / "selected-config.toml"
        self.run_setup(settings_path=selected)
        self.assertLine(f"[INFO] settings file in use: {selected}")

    def test_absent_settings_file_is_information_not_a_failure(self) -> None:
        self.assertTrue(self.run_setup())
        self.assertLine(
            "[INFO] No settings file yet. Run `fluffle add <repo>` to create it and add your first repository."
        )

    def test_old_settings_waiting_for_conversion_are_not_reported_as_absent(self) -> None:
        (self.home / "profiles.conf").write_text("root /tmp/example\n", encoding="utf-8")
        self.run_setup()
        self.assertFalse([line for line in self.lines if "No settings file yet" in line])

    # Runner image

    def test_image_is_not_built_in_check_mode(self) -> None:
        self.assertTrue(self.run_setup(check_only=True))
        self.check_daemon.assert_called_once()
        self.build_image.assert_not_called()
        self.assertFalse(any("is built" in line for line in self.lines))

    def test_image_is_not_built_when_the_daemon_is_down(self) -> None:
        self.check_daemon.return_value = (False, "down")
        self.assertFalse(self.run_setup(which=tools("git", "docker")))
        self.build_image.assert_not_called()

    def test_declined_git_still_reports_not_ready_even_with_a_running_daemon(self) -> None:
        self.answer = False
        self.assertFalse(self.run_setup(which=tools("docker", "brew"), platform="darwin"))
        self.assertLine("[FAIL] Git is not installed. Run: brew install git")
        self.assertLine("[PASS] Docker daemon 29.0")


def _done(returncode: int) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(args=[], returncode=returncode)


if __name__ == "__main__":
    unittest.main()

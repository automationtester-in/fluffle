"""docker.py without a Docker daemon: every subprocess call is replaced by a fake."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from threading import Event
from unittest import mock

from fluffle import docker
from fluffle.config import RunnerLimits


def completed(returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class CommandBuildingTests(unittest.TestCase):
    def test_upstream_preserves_tty_only_when_all_streams_are_terminals(self) -> None:
        parameters = dict(
            context=None,
            image="test:runner",
            auth_home=PurePosixPath("/auth"),
            repo=PurePosixPath("/checkout"),
            write_repo=False,
            writable_home=False,
            upstream_args=["verify", "--agent"],
            common_dir=PurePosixPath("/checkout-parent/.git"),
        )
        for streams in ((True, True, True), (True, False, True), (True, True, False), (False, True, True)):
            with (
                self.subTest(streams=streams),
                mock.patch.object(docker.sys.stdin, "isatty", return_value=streams[0]),
                mock.patch.object(docker.sys.stdout, "isatty", return_value=streams[1]),
                mock.patch.object(docker.sys.stderr, "isatty", return_value=streams[2]),
            ):
                command = docker.upstream_command(**parameters)
            self.assertEqual("-t" in command, all(streams))
            self.assertIn("-i", command)
            self.assertEqual(command[-4:], ["test:runner", "upstream", "verify", "--agent"])
            self.assertIn("type=bind,source=/checkout-parent/.git,target=/checkout-parent/.git,readonly", command)

    def test_base_adds_context_only_when_given(self) -> None:
        self.assertEqual(docker._base(None), ["docker"])
        self.assertEqual(docker._base("colima-x"), ["docker", "--context", "colima-x"])

    def test_hardening_flags_drop_capabilities_and_fix_home(self) -> None:
        args = docker.hardening_args()
        for expected in ["--read-only", "no-new-privileges", "ALL", "HOME=/auth-home"]:
            self.assertIn(expected, args)

    def test_user_args_run_as_the_host_user_on_posix(self) -> None:
        fake_os = types.SimpleNamespace(getuid=lambda: 501, getgid=lambda: 20)
        with mock.patch.object(docker, "os", fake_os):
            self.assertEqual(docker.user_args(), ["--user", "501:20"])

    def test_user_args_are_empty_without_posix_ids(self) -> None:
        # Windows has no getuid; the function must then add nothing.
        with mock.patch.object(docker, "os", types.SimpleNamespace()):
            self.assertEqual(docker.user_args(), [])

    def test_mount_args_read_only_and_writable(self) -> None:
        ro = docker.mount_args(PurePosixPath("/a/b"), "/repo", readonly=True)
        rw = docker.mount_args(PurePosixPath("/a/b"), "/reviews", readonly=False)
        self.assertEqual(ro, ["--mount", "type=bind,source=/a/b,target=/repo,readonly"])
        self.assertEqual(rw, ["--mount", "type=bind,source=/a/b,target=/reviews"])

    def test_mount_args_refuse_commas_in_paths(self) -> None:
        with self.assertRaises(docker.DockerError):
            docker.mount_args(Path("/a,b"), "/repo", readonly=True)
        with self.assertRaises(docker.DockerError):
            docker.mount_args(Path("/a"), "/re,po", readonly=True)

    def test_review_command_has_the_expected_shape(self) -> None:
        cmd = docker.review_command(
            context="ctx",
            image="img:1",
            auth_home=PurePosixPath("/auth"),
            review_dir=PurePosixPath("/rev"),
            repo=PurePosixPath("/repo/src"),
            profile="p1",
            limit=5,
            wait=True,
            request_id="rid",
            review_args=["--base", "main"],
            expected_head="abc123",
            name="fluffle-rid",
            extra_mounts=[PurePosixPath("/common/.git")],
        )
        self.assertEqual(cmd[:4], ["docker", "--context", "ctx", "run"])
        self.assertIn("--name", cmd)
        self.assertIn("REVIEWS_PER_HOUR=5", cmd)
        self.assertIn("WAIT_FOR_SLOT=1", cmd)
        self.assertIn("PROFILE_NAME=p1", cmd)
        self.assertIn("FLUFFLE_PINNED_HEAD=abc123", cmd)
        self.assertIn("/common/.git", " ".join(cmd))
        self.assertEqual(cmd[-3:], ["review", "--base", "main"])
        self.assertEqual(cmd[cmd.index("img:1") + 1], "review")

    def test_review_command_without_optional_parts(self) -> None:
        cmd = docker.review_command(
            context=None,
            image="img",
            auth_home=PurePosixPath("/auth"),
            review_dir=PurePosixPath("/rev"),
            repo=PurePosixPath("/repo"),
            profile="p",
            limit=3,
            wait=False,
            request_id="rid",
            review_args=[],
        )
        self.assertNotIn("--name", cmd)
        self.assertIn("WAIT_FOR_SLOT=0", cmd)
        self.assertNotIn("--context", cmd)

    def test_login_command_is_interactive_only_on_a_terminal(self) -> None:
        with mock.patch.object(docker.sys.stdin, "isatty", create=True, return_value=True):
            tty = docker.login_command(None, "img", PurePosixPath("/auth"), ["--x"])
        with mock.patch.object(docker.sys.stdin, "isatty", create=True, return_value=False):
            pipe = docker.login_command(None, "img", PurePosixPath("/auth"), [])
        self.assertIn("-i", tty)
        self.assertNotIn("-i", pipe)
        self.assertEqual(tty[-2:], ["login", "--x"])
        self.assertIn("type=bind,source=/auth,target=/auth-home", " ".join(tty))
        self.assertNotIn("readonly", " ".join(tty))


class RunnerLimitTests(unittest.TestCase):
    """Review, login, upstream and usage containers carry memory, CPU and process limits."""

    DEFAULT = ("--memory=4g", "--cpus=2", "--pids-limit=1024")

    def commands(self, **limits) -> dict[str, list[str]]:
        auth = PurePosixPath("/auth")
        with mock.patch.object(docker.sys.stdin, "isatty", create=True, return_value=False):
            return {
                "review": docker.review_command(
                    context=None,
                    image="img",
                    auth_home=auth,
                    review_dir=PurePosixPath("/rev"),
                    repo=PurePosixPath("/repo"),
                    profile="p",
                    limit=3,
                    wait=False,
                    request_id="rid",
                    review_args=["--base", "main"],
                    **limits,
                ),
                "login": docker.login_command(None, "img", auth, [], **limits),
                "upstream": docker.upstream_command(
                    context=None,
                    image="img",
                    auth_home=auth,
                    repo=None,
                    write_repo=False,
                    writable_home=False,
                    upstream_args=["usage"],
                    common_dir=None,
                    **limits,
                ),
                "usage": docker.usage_command(None, "img", auth, agent=False, **limits),
            }

    def limits_in(self, command: list[str]) -> list[str]:
        options = command[: command.index("img")]
        return [arg for arg in options if arg.startswith(("--memory", "--cpus", "--pids-limit"))]

    def test_default_limits_appear_before_the_image(self) -> None:
        for name, command in self.commands().items():
            with self.subTest(name):
                self.assertEqual(self.limits_in(command), list(self.DEFAULT))

    def test_configured_limits_replace_the_defaults(self) -> None:
        for name, command in self.commands(limits=RunnerLimits("8g", "1.5", 4096)).items():
            with self.subTest(name):
                self.assertEqual(self.limits_in(command), ["--memory=8g", "--cpus=1.5", "--pids-limit=4096"])

    def test_a_limit_set_to_none_is_left_off(self) -> None:
        self.assertEqual(docker.limit_args(RunnerLimits(None, None, None)), [])
        self.assertEqual(docker.limit_args(RunnerLimits(None, "1", None)), ["--cpus=1"])
        self.assertEqual(docker.limit_args(RunnerLimits("2g", None, 64)), ["--memory=2g", "--pids-limit=64"])
        for name, command in self.commands(limits=RunnerLimits(None, None, None)).items():
            with self.subTest(name):
                self.assertEqual(self.limits_in(command), [])


class SupplyChainPinTests(unittest.TestCase):
    """The runner image's inputs are pinned, and CI keeps CodeRabbit layers out of shared caches."""

    REPO = Path(__file__).resolve().parents[1]

    def test_base_image_and_installer_are_pinned(self) -> None:
        dockerfile = (self.REPO / "src/fluffle/image/Dockerfile").read_text(encoding="utf-8")
        stages = [line for line in dockerfile.splitlines() if line.startswith("FROM ")]
        external = [line for line in stages if line.split()[1] != "runtime"]
        self.assertEqual(len(external), 1)
        self.assertRegex(external[0], r"^FROM debian:bookworm-slim@sha256:[0-9a-f]{64} AS runtime$")
        self.assertRegex(dockerfile, r"(?m)^ARG CODERABBIT_INSTALL_SHA256=[0-9a-f]{64}$")
        self.assertRegex(dockerfile, r"(?m)^ARG CODERABBIT_VERSION=[0-9]+\.[0-9]+\.[0-9]+$")
        run = dockerfile.split('RUN curl -fsSL -o /tmp/coderabbit-install.sh "$CODERABBIT_INSTALL_URL"', 1)[1]
        check = run.index('echo "$CODERABBIT_INSTALL_SHA256  /tmp/coderabbit-install.sh" | sha256sum -c - \\\n && ')
        self.assertLess(check, run.index("sh /tmp/coderabbit-install.sh"))

    def test_ci_does_not_export_a_shared_image_cache(self) -> None:
        workflow = (self.REPO / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertNotIn("cache-to", workflow)
        self.assertNotIn("type=gha", workflow)


class CommandRunningTests(unittest.TestCase):
    def test_coderabbit_version_runs_without_network_or_mounts(self) -> None:
        with mock.patch.object(docker, "_run_captured", return_value=completed(stdout="0.9.7\n")) as call:
            self.assertEqual(docker.coderabbit_version("example-context", "test:runner"), "0.9.7")
        (args,) = call.call_args.args
        self.assertEqual(args[:4], ["docker", "--context", "example-context", "run"])
        self.assertEqual(args[args.index("--network") + 1], "none")
        self.assertNotIn("--mount", args)
        self.assertEqual(args[-4:], ["--entrypoint", "coderabbit", "test:runner", "--version"])

    def test_coderabbit_version_rejects_failed_or_empty_output(self) -> None:
        with mock.patch.object(docker, "_run_captured", side_effect=[completed(1), completed()]):
            for _ in range(2):
                with self.assertRaises(docker.DockerError):
                    docker.coderabbit_version(None, "test:runner")

    def test_run_captured_raises_when_docker_is_missing(self) -> None:
        with mock.patch.object(docker.subprocess, "run", side_effect=FileNotFoundError):
            with self.assertRaises(docker.DockerError):
                docker._run_captured(["docker", "info"])

    def test_check_daemon_reports_version_or_last_error_line(self) -> None:
        with mock.patch.object(docker, "_run_captured", return_value=completed(0, "29.0\n")):
            self.assertEqual(docker.check_daemon(None), (True, "29.0"))
        with mock.patch.object(docker, "_run_captured", return_value=completed(1, "", "line1\nCannot connect")):
            self.assertEqual(docker.check_daemon(None), (False, "Cannot connect"))
        with mock.patch.object(docker, "_run_captured", return_value=completed(1, "", "")):
            self.assertEqual(docker.check_daemon(None), (False, "docker info failed"))

    def test_worker_runtime_requires_local_rootless_docker_and_an_approved_image(self) -> None:
        image = "sha256:" + "1" * 64
        local = completed(stdout="unix:///run/user/example/docker.sock\n")
        rootless = completed(stdout="name=seccomp\nname=rootless\n")
        inspected = completed(stdout=image + "\n")
        for context, selected, responses in (
            (None, image, []),
            ("worker", "fluffle:local", []),
            ("worker", image, [completed(1)]),
            ("worker", image, [completed(stdout="ssh://worker.example.com")]),
            ("worker", image, [local, completed(1)]),
            ("worker", image, [local, completed(stdout="name=seccomp\n")]),
            ("worker", image, [local, rootless, completed(1)]),
            ("worker", image, [local, rootless, completed(stdout="sha256:" + "2" * 64)]),
        ):
            with (
                mock.patch.object(docker, "_run_captured", side_effect=responses),
                self.assertRaises(docker.DockerError),
            ):
                docker.verify_worker_runtime(context, selected)
        with mock.patch.object(docker, "_run_captured", side_effect=[local, rootless, inspected]) as run:
            docker.verify_worker_runtime("worker", image)
            self.assertEqual(run.call_args.args[0][-1], image)
            self.assertEqual([probe.kwargs["timeout"] for probe in run.call_args_list], [30, 30, 30])
        for responses in ([], [local], [local, rootless]):
            with (
                mock.patch.object(
                    docker, "_run_captured", side_effect=[*responses, subprocess.TimeoutExpired("docker", 1)]
                ),
                self.assertRaisesRegex(docker.DockerError, "probe timed out"),
            ):
                docker.verify_worker_runtime("worker", image)
        target = docker.DockerTarget(Path("private-config"), "snapshot")
        with mock.patch.object(docker, "_run_captured", side_effect=[local, rootless, inspected]) as run:
            docker.verify_worker_runtime(target, image)
            command = run.call_args_list[0].args[0]
            self.assertEqual(command[:5], ["docker", "--config", "private-config", "--context", "snapshot"])
            self.assertEqual(command[-1], "snapshot")

    def test_build_image_reports_missing_dockerfile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(docker.DockerError) as ctx:
                docker.build_image(None, "img", Path(tmp))
        self.assertIn("Dockerfile not found", str(ctx.exception))

    def test_build_image_runs_docker_build(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "Dockerfile").write_text("FROM scratch\n", encoding="utf-8", newline="\n")
            answers = [completed(0, "configuration-id\n"), completed(0, "image-id\n")]
            with mock.patch.object(docker, "_run_captured", side_effect=answers) as run:
                self.assertEqual(docker.build_image("ctx", "img:1", Path(tmp)), "image-id")
        build, inspect = run.call_args_list
        self.assertEqual(build.args[0][:3], ["docker", "--context", "ctx"])
        self.assertIn("build", build.args[0])
        self.assertIn("inspect", inspect.args[0])
        # Without this, Docker's containerd image store gives every build another ID.
        self.assertEqual(build.kwargs["env"]["BUILDX_NO_DEFAULT_ATTESTATIONS"], "1")

    def test_image_id_is_unknown_when_docker_does_not_say(self) -> None:
        with mock.patch.object(docker, "_run_captured", return_value=completed(0, "sha256:abc\n")):
            self.assertEqual(docker.image_id("ctx", "img:1"), "sha256:abc")
        with mock.patch.object(docker, "_run_captured", return_value=completed(0, "a" * 64 + "\n")):  # Podman
            self.assertEqual(docker.image_id("ctx", "img:1"), "sha256:" + "a" * 64)
        with mock.patch.object(docker, "_run_captured", return_value=completed(1)):
            self.assertIsNone(docker.image_id("ctx", "img:1"))
        with mock.patch.object(docker, "_run_captured", side_effect=docker.DockerError("missing")):
            self.assertIsNone(docker.image_id("ctx", "img:1"))

    def test_a_build_without_buildx_names_the_missing_package(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
            for output, hinted in (
                ("the --mount option requires BuildKit. Refer to ...", True),
                ("ERROR: BuildKit is enabled but the buildx component is missing or broken.", True),
                ("no space", False),
            ):
                with (
                    self.subTest(output),
                    mock.patch.object(docker, "_run_captured", return_value=completed(1, "", output)),
                    self.assertRaises(docker.DockerError) as raised,
                ):
                    docker.build_image("ctx", "img:1", Path(tmp))
                self.assertIn(output, str(raised.exception))
                self.assertEqual("docker-buildx" in str(raised.exception), hinted)

    def test_build_image_failure_includes_the_tail_of_the_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "Dockerfile").write_text("FROM scratch\n", encoding="utf-8", newline="\n")
            with mock.patch.object(docker, "_run_captured", return_value=completed(1, "", "boom")):
                with self.assertRaises(docker.DockerError) as ctx:
                    docker.build_image(None, "img", Path(tmp))
        self.assertIn("boom", str(ctx.exception))

    def test_cancel_watcher_keeps_waiting_until_the_run_finishes(self) -> None:
        finished = mock.Mock()
        finished.wait.side_effect = [False, True]
        stop = mock.Mock()
        docker._stop_cancelled_container(mock.Mock(), Event(), finished, stop)
        stop.assert_not_called()

    def test_cancelled_docker_run_retries_until_the_container_exists(self) -> None:
        proc = mock.Mock()
        proc.poll.return_value = None
        stop = mock.Mock(side_effect=[False, True])
        cancellation = Event()
        cancellation.set()
        docker._stop_cancelled_container(proc, cancellation, Event(), stop)
        self.assertEqual(stop.call_count, 2)
        proc.kill.assert_not_called()

    def test_cancelled_docker_run_reaps_cli_after_unconfirmed_stop(self) -> None:
        for failure in (None, ProcessLookupError()):
            with self.subTest(failure=failure):
                proc = mock.Mock()
                proc.poll.return_value = None
                proc.kill.side_effect = failure
                cancellation = Event()
                cancellation.set()
                with mock.patch.object(docker.time, "monotonic", side_effect=[0, 3]):
                    docker._stop_cancelled_container(proc, cancellation, Event(), lambda: False)
                proc.kill.assert_called_once()

    def test_cancelled_docker_run_does_not_stop_an_exited_cli(self) -> None:
        proc = mock.Mock()
        proc.poll.return_value = 0
        stop = mock.Mock()
        cancellation = Event()
        cancellation.set()
        docker._stop_cancelled_container(proc, cancellation, Event(), stop)
        stop.assert_not_called()

    def test_logging_starts_and_joins_cancel_watcher(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cancellation = Event()
            rc = docker.run_container(
                [sys.executable, "-c", "print('finished')"],
                log_path=Path(tmp) / "live.log",
                on_abort=lambda: self.fail("a normal completion must not stop Docker"),
                cancellation=cancellation,
            )
        self.assertEqual(rc, 0)

    def test_run_container_without_a_log_inherits_stdio(self) -> None:
        with mock.patch.object(docker.subprocess, "run", return_value=completed(7)) as run:
            self.assertEqual(docker.run_container(["docker", "run"]), 7)
        self.assertFalse(run.call_args.kwargs.get("capture_output", False))

    def test_run_container_without_a_log_reports_missing_docker(self) -> None:
        with mock.patch.object(docker.subprocess, "run", side_effect=FileNotFoundError):
            with self.assertRaises(docker.DockerError):
                docker.run_container(["docker", "run"])

    def test_run_container_with_a_log_tees_output(self) -> None:
        code = "import sys; print('one'); print('two'); sys.exit(4)"
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "nested" / "rid.log"
            rc = docker.run_container([sys.executable, "-c", code], log_path=log)
            self.assertEqual(rc, 4)
            self.assertEqual(log.read_text(encoding="utf-8"), "one\ntwo\n")
            if os.name == "posix":  # Windows has no owner-only permission bits to check
                self.assertEqual(os.stat(log).st_mode & 0o777, 0o600)

    def test_a_retry_appends_after_the_previous_attempts_log_offset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "review.log"
            refused = [sys.executable, "-c", "print('quota refused')"]
            started = [sys.executable, "-c", "print('new attempt')"]
            docker.run_container(refused, log_path=log)
            original = log.read_bytes()
            docker.run_container(started, log_path=log)
            output = log.read_bytes()
            self.assertTrue(output.startswith(original))
            self.assertEqual(output[len(original) :].splitlines(), [b"new attempt"])

    def test_run_container_opens_the_log_before_starting_docker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(docker, "_open_log", side_effect=OSError("unwritable")),
                mock.patch.object(docker.subprocess, "Popen") as popen,
            ):
                with self.assertRaises(OSError):
                    docker.run_container(["docker"], log_path=Path(tmp) / "x.log")
            popen.assert_not_called()

    def test_run_container_with_a_log_reports_missing_docker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(docker.subprocess, "Popen", side_effect=FileNotFoundError):
                with self.assertRaises(docker.DockerError):
                    docker.run_container(["docker"], log_path=Path(tmp) / "x.log")

    def test_a_capture_failure_after_launch_stops_the_container(self) -> None:
        def broken_stream():
            yield "a line\n"
            raise OSError("pipe broke")

        proc = mock.Mock()
        proc.stdout = broken_stream()
        on_abort = mock.Mock(return_value=True)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(docker.subprocess, "Popen", return_value=proc):
            with self.assertRaises(OSError):
                docker.run_container(["docker"], log_path=Path(tmp) / "x.log", on_abort=on_abort)
        proc.kill.assert_called_once()
        on_abort.assert_called_once()

    def test_a_failed_kill_still_stops_the_container_and_keeps_the_original_error(self) -> None:
        def broken_stream():
            yield "a line\n"
            raise OSError("pipe broke")

        proc = mock.Mock()
        proc.stdout = broken_stream()
        proc.kill.side_effect = OSError("no such process")
        on_abort = mock.Mock(return_value=True)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(docker.subprocess, "Popen", return_value=proc):
            with self.assertRaises(OSError) as raised:
                docker.run_container(["docker"], log_path=Path(tmp) / "x.log", on_abort=on_abort)
        self.assertEqual(str(raised.exception), "pipe broke")
        on_abort.assert_called_once()

    def test_closed_stderr_cannot_skip_container_cleanup(self) -> None:
        def broken_stream():
            yield "a line\n"
            raise OSError("pipe broke")

        proc = mock.Mock()
        proc.stdout = broken_stream()
        proc.kill.side_effect = OSError("no such process")
        on_abort = mock.Mock(return_value=True)
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(docker.subprocess, "Popen", return_value=proc),
            mock.patch("sys.stderr") as stderr,
            self.assertRaisesRegex(OSError, "pipe broke"),
        ):
            stderr.write.side_effect = ValueError("closed")
            docker.run_container(["docker"], log_path=Path(tmp) / "x.log", on_abort=on_abort)
        on_abort.assert_called_once()

    def test_a_failed_container_stop_does_not_replace_the_original_error(self) -> None:
        def broken_stream():
            yield "a line\n"
            raise OSError("pipe broke")

        proc = mock.Mock()
        proc.stdout = broken_stream()
        on_abort = mock.Mock(side_effect=RuntimeError("docker unreachable"))
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(docker.subprocess, "Popen", return_value=proc):
            with mock.patch("sys.stderr") as err, self.assertRaises(OSError) as raised:
                docker.run_container(["docker"], log_path=Path(tmp) / "x.log", on_abort=on_abort)
        self.assertEqual(str(raised.exception), "pipe broke")
        text = "".join(str(c.args[0]) for c in err.write.call_args_list if c.args)
        self.assertIn("could not stop the container", text)

    def test_a_failure_before_launch_stops_nothing(self) -> None:
        on_abort = mock.Mock()
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(docker, "_open_log", side_effect=OSError("unwritable")),
                mock.patch.object(docker.subprocess, "Popen") as popen,
            ):
                with self.assertRaises(OSError):
                    docker.run_container(["docker"], log_path=Path(tmp) / "x.log", on_abort=on_abort)
        popen.assert_not_called()
        on_abort.assert_not_called()

    def test_run_container_keeps_going_when_the_stdout_write_fails(self) -> None:
        def broken_write(_text: str) -> int:
            raise OSError("closed pipe")

        fake_sys = types.SimpleNamespace(stdout=types.SimpleNamespace(write=broken_write, flush=lambda: None))
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "x.log"
            proc = mock.Mock()
            proc.stdout = io.StringIO("a line\nsecond line\n")
            proc.wait.return_value = 5
            with (
                mock.patch.object(docker.subprocess, "Popen", return_value=proc),
                mock.patch.object(docker, "sys", fake_sys),
            ):
                self.assertEqual(docker.run_container(["docker"], log_path=log), 5)
            proc.kill.assert_not_called()
            self.assertEqual(log.read_text(encoding="utf-8"), "a line\nsecond line\n")

    def test_run_container_keeps_going_when_the_log_write_fails(self) -> None:
        class BrokenLog:
            def write(self, _text: str) -> int:
                raise OSError("disk full")

            def close(self) -> None:
                return None

            def __enter__(self):
                return self

            def __exit__(self, *_exc) -> bool:
                return False

        with tempfile.TemporaryDirectory() as tmp:
            proc = mock.Mock()
            proc.stdout = io.StringIO("a line\nsecond line\n")
            proc.wait.return_value = 3
            out = io.StringIO()
            with (
                mock.patch.object(docker.subprocess, "Popen", return_value=proc),
                mock.patch.object(docker, "_open_log", return_value=BrokenLog()),
                mock.patch.object(docker, "sys", types.SimpleNamespace(stdout=out)),
            ):
                self.assertEqual(docker.run_container(["docker"], log_path=Path(tmp) / "x.log"), 3)
            proc.kill.assert_not_called()
            self.assertEqual(out.getvalue(), "a line\nsecond line\n")

    def test_a_log_that_cannot_be_closed_does_not_change_the_exit_code(self) -> None:
        class UnclosableLog:
            def write(self, _text: str) -> int:
                return 0

            def close(self) -> None:
                raise OSError("disk full on flush")

        proc = mock.Mock()
        proc.stdout = io.StringIO("a line\n")
        proc.wait.return_value = 0
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(docker.subprocess, "Popen", return_value=proc),
            mock.patch.object(docker, "_open_log", return_value=UnclosableLog()),
            mock.patch("sys.stderr") as err,
        ):
            rc = docker.run_container(["docker"], log_path=Path(tmp) / "x.log")
        self.assertEqual(rc, 0)
        text = "".join(str(c.args[0]) for c in err.write.call_args_list if c.args)
        self.assertIn("could not finish the live log", text)

    def test_stop_that_times_out_or_cannot_run_docker_is_not_confirmed(self) -> None:
        with mock.patch.object(docker, "_run_captured", side_effect=subprocess.TimeoutExpired("docker", 900)):
            self.assertFalse(docker.stop_container("ctx", "c1"))
        with mock.patch.object(docker, "_run_captured", side_effect=docker.DockerError("no docker")):
            self.assertFalse(docker.stop_container("ctx", "c1"))

    def test_run_container_reaps_the_process_when_reading_output_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = mock.Mock()
            proc.stdout = mock.MagicMock()
            proc.stdout.__iter__.side_effect = OSError("read failed")
            with (
                mock.patch.object(docker.subprocess, "Popen", return_value=proc),
                mock.patch.object(docker, "sys", types.SimpleNamespace(stdout=io.StringIO())),
            ):
                with self.assertRaises(OSError):
                    docker.run_container(["docker"], log_path=Path(tmp) / "x.log")
            proc.kill.assert_called_once()
            proc.wait.assert_called_once()

    def test_probe_status_reads_the_account_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            auth = Path(tmp)
            out = "Logged in\n  Account: someone@example.com\n"
            with mock.patch.object(docker, "_run_captured", return_value=completed(0, out)):
                ok, account = docker.probe_status(None, "img", auth)
            self.assertTrue(ok)
            self.assertEqual(account, "Account: someone@example.com")

    def test_probe_status_without_an_account_line_is_not_logged_in(self) -> None:
        out = "x Account: a@b\n"  # the account line must start the line
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(docker, "_run_captured", return_value=completed(0, out)):
                self.assertEqual(docker.probe_status(None, "img", Path(tmp)), (False, None))

    def test_probe_status_not_logged_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(docker, "_run_captured", return_value=completed(1, "")):
                self.assertEqual(docker.probe_status(None, "img", Path(tmp)), (False, None))
            with mock.patch.object(docker, "_run_captured", return_value=completed(0, "nothing here")):
                self.assertEqual(docker.probe_status(None, "img", Path(tmp)), (False, None))

    def test_container_logs_returns_output_or_none(self) -> None:
        with mock.patch.object(docker.subprocess, "run", return_value=completed(0, b"out", b"err")):
            self.assertEqual(docker.container_logs(None, "c"), b"outerr")
        with mock.patch.object(docker.subprocess, "run", return_value=completed(1)):
            self.assertIsNone(docker.container_logs(None, "c"))
        with mock.patch.object(docker.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(docker.container_logs(None, "c"))
        with mock.patch.object(docker.subprocess, "run", side_effect=subprocess.TimeoutExpired("docker", 30)):
            self.assertIsNone(docker.container_logs(None, "c"))

    def test_recoverable_container_is_created_then_started_by_id(self) -> None:
        args = ["docker", "--context", "ctx", "run", "--rm", "--name", "fluffle-r1", "fixture"]
        proc = mock.Mock()
        proc.stdout = io.StringIO("")
        proc.wait.return_value = 75
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(docker, "_run_captured", return_value=completed(stdout="container-id\n")) as create,
            mock.patch.object(docker.subprocess, "Popen", return_value=proc) as start,
            mock.patch.object(docker, "remove_review_container") as remove,
        ):
            result = docker.run_container(args, log_path=Path(tmp) / "log", recoverable_review=("ctx", "fluffle-r1"))
        self.assertEqual(result, 75)
        create.assert_called_once_with([*args[:3], "create", *args[4:]], timeout=60)
        self.assertEqual(start.call_args.args[0], [*args[:3], "start", "--attach", "container-id"])
        remove.assert_called_once_with("ctx", "fluffle-r1")

    def test_recoverable_container_reports_create_failure(self) -> None:
        args = ["docker", "run", "--rm", "fixture"]
        timeout = docker.subprocess.TimeoutExpired("docker", 60)
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(docker, "_run_captured") as create,
            mock.patch.object(docker, "remove_review_container") as remove,
        ):
            for outcome, message in (
                (completed(1, stderr="create failed"), "create failed"),
                (completed(1), "could not create the review container"),
                (timeout, "cleanup remains pending"),
            ):
                create.side_effect = outcome if isinstance(outcome, BaseException) else None
                create.return_value = outcome
                with self.assertRaisesRegex(docker.DockerError, message):
                    docker.run_container(args, log_path=Path(tmp) / "log", recoverable_review=(None, "fluffle-r1"))
        self.assertEqual(remove.call_args_list, [mock.call(None, "fluffle-r1")] * 2)

    def test_recoverable_container_keeps_unconfirmed_cleanup_as_pending(self) -> None:
        args = ["docker", "run", "--rm", "fixture"]
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(docker, "_run_captured", return_value=completed(1, stderr="create failed")),
            mock.patch.object(docker, "remove_review_container", return_value=False),
        ):
            with self.assertRaises(docker.CleanupPendingError):
                docker.run_container(args, log_path=Path(tmp) / "log", recoverable_review=(None, "fluffle-r1"))

    def test_recoverable_container_is_never_started_after_a_stop_during_create(self) -> None:
        args = ["docker", "run", "--rm", "fixture"]
        cancel = threading.Event()
        cancel.set()
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(docker, "_run_captured", return_value=completed(stdout="container-id")),
            mock.patch.object(docker.subprocess, "Popen") as popen,
            mock.patch.object(docker, "remove_review_container") as remove,
        ):
            rc = docker.run_container(
                args, log_path=Path(tmp) / "log", cancellation=cancel, recoverable_review=("ctx", "fluffle-r1")
            )
        self.assertEqual(rc, docker.CANCELLED_BEFORE_START)
        popen.assert_not_called()
        remove.assert_called_once_with("ctx", "fluffle-r1")

    def test_recoverable_container_checks_durable_cancel_guard_before_start(self) -> None:
        @contextmanager
        def cancelled_start():
            yield False

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(docker, "_run_captured", return_value=completed(stdout="container-id")),
            mock.patch.object(docker.subprocess, "Popen") as popen,
            mock.patch.object(docker, "remove_review_container", return_value=True) as remove,
        ):
            rc = docker.run_container(
                ["docker", "run", "fixture"],
                log_path=Path(tmp) / "log",
                recoverable_review=("ctx", "fluffle-r1"),
                start_guard=cancelled_start,
            )
        self.assertEqual(rc, docker.CANCELLED_BEFORE_START)
        popen.assert_not_called()
        remove.assert_called_once_with("ctx", "fluffle-r1")

    def test_nonrecoverable_container_returns_on_prestart_cancellation(self) -> None:
        cancel = threading.Event()
        cancel.set()
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(docker, "_run_captured", return_value=completed(stdout="container-id")),
            mock.patch.object(docker.subprocess, "Popen") as popen,
            mock.patch.object(docker, "remove_review_container") as remove,
        ):
            rc = docker.run_container(["docker", "run", "fixture"], log_path=Path(tmp) / "log", cancellation=cancel)
        self.assertEqual(rc, docker.CANCELLED_BEFORE_START)
        popen.assert_not_called()
        remove.assert_not_called()

    def test_daemon_id_identifies_the_daemon_behind_a_context(self) -> None:
        with mock.patch.object(docker, "_run_captured") as info:
            for outcome, expected in (
                (completed(stdout="ABCD:1234\n"), "ABCD:1234"),
                (completed(1, stderr="cannot connect"), None),
                (docker.subprocess.TimeoutExpired("docker", 10), None),
                (docker.DockerError("missing"), None),
            ):
                info.side_effect = [outcome]
                self.assertEqual(docker.daemon_id("ctx"), expected)
            info.assert_called_with(["docker", "--context", "ctx", "info", "--format", "{{.ID}}"], timeout=10)

    def test_pin_target_imports_an_attempt_owned_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client_config = Path(tmp) / "docker-client"
            client_config.mkdir()
            plugin_dir = client_config / "cli-plugins"
            plugin_dir.mkdir()
            (plugin_dir / "docker-buildx").write_text("plugin", encoding="utf-8", newline="\n")
            (client_config / "config.json").write_text(
                '{"proxies":{"default":{"httpProxy":"http://proxy.example:8080"}},'
                '"HttpHeaders":{"X-Proxy-Token":"header-placeholder"},'
                '"cliPluginsExtraDirs":["/opt/docker/plugins"],"auths":{"ignored":"secret"}}',
                encoding="utf-8",
            )
            calls: list[list[str]] = []

            def run(args: list[str], **kwargs: object):
                calls.append(args)
                if args[1:3] == ["context", "export"]:
                    Path(args[-1]).write_bytes(b"context")
                return completed(0)

            with (
                mock.patch.dict(
                    os.environ,
                    {"DOCKER_HOST": "", "DOCKER_CONTEXT": "", "DOCKER_CONFIG": str(client_config)},
                ),
                mock.patch.object(docker, "_run_captured", side_effect=run),
            ):
                target = docker.pin_target("ctx", Path(tmp), "request-1", "run-1")
            self.assertEqual(target.context, "fluffle-run-1")
            self.assertEqual(
                docker._base(target), ["docker", "--config", str(target.config_dir), "--context", target.context]
            )
            self.assertEqual(calls[0][2:4], ["export", "ctx"])
            self.assertIn("--config", calls[1])
            self.assertEqual(calls[1][-2:], ["fluffle-run-1", calls[0][-1]])
            private_config = json.loads((target.config_dir / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(
                private_config,
                {
                    "proxies": {"default": {"httpProxy": "http://proxy.example:8080"}},
                    "HttpHeaders": {"X-Proxy-Token": "header-placeholder"},
                    "cliPluginsExtraDirs": ["/opt/docker/plugins"],
                },
            )
            self.assertEqual(
                (target.config_dir / "cli-plugins" / "docker-buildx").read_text(encoding="utf-8"), "plugin"
            )
            docker.release_target(target)
            self.assertFalse(target.config_dir.parent.exists())
            self.assertIsNone(docker.target_from_run({}))
            self.assertEqual(
                docker.target_from_run(
                    {"docker_context": "fluffle-run-1", "docker_config_dir": str(target.config_dir)}
                ),
                target,
            )
            docker.release_target(None)

    def test_pin_target_does_not_copy_invalid_client_config_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "client"
            source.mkdir()
            (source / "config.json").write_text("[]", encoding="utf-8", newline="\n")

            def run(args: list[str], **_kwargs: object):
                if args[1:3] == ["context", "export"]:
                    Path(args[-1]).write_bytes(b"context")
                return completed(0)

            with (
                mock.patch.dict(os.environ, {"DOCKER_CONFIG": str(source), "DOCKER_HOST": "", "DOCKER_CONTEXT": ""}),
                mock.patch.object(docker, "_run_captured", side_effect=run),
            ):
                target = docker.pin_target("ctx", Path(tmp) / "state", "req-1", "run-1")
            self.assertFalse((target.config_dir / "config.json").exists())
            docker.release_target(target)

    def test_target_for_attempt_reconstructs_private_context_path(self) -> None:
        target = docker.target_for_attempt(Path("/state"), "req-1", "run-1")
        self.assertEqual(target.config_dir, Path("/state/docker-targets/req-1/run-1/config"))
        self.assertEqual(target.context, "fluffle-run-1")

    def test_pin_target_refuses_missing_context_and_failed_exports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.dict(os.environ, {"DOCKER_HOST": "", "DOCKER_CONTEXT": ""}),
                mock.patch.object(docker, "active_context", return_value=None),
            ):
                with self.assertRaisesRegex(docker.DockerError, "identify the active Docker context"):
                    docker.pin_target(None, Path(tmp), "request-1", "run-1")
            with (
                mock.patch.dict(os.environ, {"DOCKER_HOST": "", "DOCKER_CONTEXT": ""}),
                mock.patch.object(docker, "_run_captured", return_value=completed(1)),
            ):
                with self.assertRaisesRegex(docker.DockerError, "snapshot the selected Docker context"):
                    docker.pin_target("ctx", Path(tmp), "request-1", "run-2")
            with (
                mock.patch.dict(os.environ, {"DOCKER_HOST": "", "DOCKER_CONTEXT": ""}),
                mock.patch.object(docker, "_run_captured", return_value=completed(0)),
            ):
                with self.assertRaisesRegex(docker.DockerError, "snapshot the selected Docker context"):
                    docker.pin_target("ctx", Path(tmp), "request-1", "run-3")
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "DOCKER_HOST": "tcp://docker.example:2376",
                        "DOCKER_TLS": "",
                        "DOCKER_TLS_VERIFY": "",
                        "DOCKER_CERT_PATH": "",
                    },
                ),
                mock.patch.object(docker, "_run_captured", return_value=completed(1)),
            ):
                with self.assertRaisesRegex(docker.DockerError, "snapshot the configured Docker host"):
                    docker.pin_target(None, Path(tmp), "request-1", "run-4")

            def import_failure(args: list[str], **kwargs: object):
                if args[1:3] == ["context", "export"]:
                    Path(args[-1]).write_bytes(b"context")
                if args[3:5] == ["context", "import"]:
                    return completed(1)
                return completed(0)

            with (
                mock.patch.dict(os.environ, {"DOCKER_HOST": "", "DOCKER_CONTEXT": ""}),
                mock.patch.object(docker, "_run_captured", side_effect=import_failure),
            ):
                with self.assertRaisesRegex(docker.DockerError, "import the pinned Docker context"):
                    docker.pin_target("ctx", Path(tmp), "request-1", "run-5")
            with (
                mock.patch.dict(os.environ, {"DOCKER_HOST": "", "DOCKER_CONTEXT": ""}),
                mock.patch.object(docker, "_run_captured", side_effect=subprocess.TimeoutExpired("docker", 30)),
            ):
                with self.assertRaisesRegex(docker.DockerError, "context snapshot timed out"):
                    docker.pin_target("ctx", Path(tmp), "request-1", "run-6")

    def test_pin_target_cleans_up_timed_out_temporary_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.dict(
                    os.environ,
                    {"DOCKER_HOST": "tcp://docker.example:2376", "DOCKER_TLS": "", "DOCKER_TLS_VERIFY": ""},
                ),
                mock.patch.object(
                    docker,
                    "_run_captured",
                    side_effect=[
                        subprocess.TimeoutExpired("docker", 30),
                        subprocess.TimeoutExpired("docker", 30),
                    ],
                ) as run,
            ):
                with self.assertRaisesRegex(docker.DockerError, "context snapshot timed out"):
                    docker.pin_target(None, Path(tmp), "request-1", "run-1")
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args_list[-1].args[0][2:4], ["rm", "--force"])

    def test_pin_target_cleans_temporary_context_when_target_directory_setup_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls: list[list[str]] = []

            def run(args: list[str], **_kwargs: object):
                calls.append(args)
                return completed(0)

            with (
                mock.patch.dict(
                    os.environ,
                    {"DOCKER_HOST": "tcp://docker.example:2376", "DOCKER_TLS": "", "DOCKER_TLS_VERIFY": ""},
                ),
                mock.patch.object(docker, "_run_captured", side_effect=run),
                mock.patch.object(docker, "restrict_directory", side_effect=PermissionError("denied")),
            ):
                with self.assertRaisesRegex(PermissionError, "denied"):
                    docker.pin_target(None, Path(tmp), "request-1", "run-1")

            self.assertEqual(calls[0][1:3], ["context", "create"])
            self.assertEqual(calls[-1][2:4], ["rm", "--force"])
            self.assertEqual(calls[0][3], calls[-1][-1])

    def test_pin_target_refuses_verified_tls_without_ca_certificate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls: list[list[str]] = []

            def run(args: list[str], **kwargs: object):
                calls.append(args)
                if args[1:3] == ["context", "export"]:
                    Path(args[-1]).write_bytes(b"context")
                return completed(0)

            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "DOCKER_HOST": "tcp://docker.example:2376",
                        "DOCKER_TLS": "",
                        "DOCKER_TLS_VERIFY": "1",
                        "DOCKER_CERT_PATH": str(Path(tmp) / "missing-certs"),
                    },
                ),
                mock.patch.object(docker, "_run_captured", side_effect=run),
            ):
                with self.assertRaisesRegex(docker.DockerError, "CA certificate is missing"):
                    docker.pin_target(None, Path(tmp) / "state", "request-3", "run-3")
            self.assertEqual(calls, [])

    def test_pin_target_keeps_verified_tls_when_ca_is_available(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            certs = Path(tmp) / "certs"
            certs.mkdir()
            (certs / "ca.pem").touch()

            def run(args: list[str], **kwargs: object):
                if args[1:3] == ["context", "export"]:
                    Path(args[-1]).write_bytes(b"context")
                return completed()

            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "DOCKER_HOST": "tcp://docker.example:2376",
                        "DOCKER_TLS": "",
                        "DOCKER_TLS_VERIFY": "1",
                        "DOCKER_CERT_PATH": "",
                        "DOCKER_CONFIG": str(certs),
                    },
                ),
                mock.patch.object(docker, "_run_captured", side_effect=run),
            ):
                target = docker.pin_target(None, Path(tmp) / "state", "request-3", "run-4")
            docker.release_target(target)

    def test_recoverable_create_callbacks_bracket_the_docker_call(self) -> None:
        args = ["docker", "run", "--rm", "fixture"]
        events: list[str] = []

        def run(_args: list[str], **_kwargs: object):
            events.append("create")
            return completed(stdout="container-id")

        def create(args: list[str], timeout: float, on_process, permit_path: Path | None = None):
            on_process(123)
            if permit_path is not None:
                permit_path.touch()
            return run(args)

        proc = mock.Mock()
        proc.stdout = io.StringIO("")
        proc.wait.return_value = 0
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(docker, "_run_captured", side_effect=run),
            mock.patch.object(docker, "_run_create_supervised", side_effect=create),
            mock.patch.object(docker.subprocess, "Popen", return_value=proc),
        ):
            self.assertEqual(
                docker.run_container(
                    args,
                    log_path=Path(tmp) / "log",
                    recoverable_review=(None, "fluffle-r1"),
                    on_create_started=lambda: events.append("started"),
                    on_create_process=lambda pid: events.append(f"pid:{pid}"),
                    on_create_settled=lambda: events.append("settled"),
                ),
                0,
            )
        self.assertEqual(events, ["started", "pid:123", "create", "settled"])

    def test_supervised_create_records_its_pid_before_running_docker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pids: list[int] = []
            permit = Path(tmp) / "create-permitted"
            # The helper relays the grandchild's bytes verbatim, so the child must write raw bytes (LF
            # only); text mode would translate newlines to the platform line ending on Windows.
            result = docker._run_create_supervised(
                [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'created\\n')"], 5, pids.append, permit
            )
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "created\n")
            self.assertEqual(len(pids), 1)
            self.assertGreater(pids[0], 0)
            self.assertTrue(permit.is_file())

    def test_supervised_create_ignores_modules_in_the_current_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "planted-code-ran"
            for module in ("signal", "subprocess"):
                (Path(tmp) / f"{module}.py").write_text(
                    f"open({str(marker)!r}, 'w').close()\nraise SystemExit(0)\n", encoding="utf-8"
                )
            with contextlib.chdir(tmp):
                result = docker._run_create_supervised(
                    [sys.executable, "-P", "-c", "print('created')"], 30, lambda _pid: None
                )
            self.assertFalse(marker.exists())
            self.assertEqual(result.stdout.strip(), "created")

    def test_supervised_create_does_not_run_command_if_pid_cannot_be_saved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "ran"
            permit = Path(tmp) / "create-permitted"
            code = f"from pathlib import Path; Path({str(marker)!r}).touch()"
            with self.assertRaisesRegex(OSError, "state unavailable"):
                docker._run_create_supervised(
                    [sys.executable, "-c", code],
                    5,
                    lambda _pid: (_ for _ in ()).throw(OSError("state unavailable")),
                    permit,
                )
            self.assertFalse(marker.exists())
            self.assertFalse(permit.exists())

    def test_supervised_create_timeout_terminates_the_helper(self) -> None:
        with self.assertRaises(subprocess.TimeoutExpired):
            docker._run_create_supervised([sys.executable, "-c", "import time; time.sleep(5)"], 0.05, lambda _pid: None)

    def test_supervised_create_kills_helper_when_termination_times_out(self) -> None:
        proc = mock.Mock()
        proc.stdin = mock.Mock()
        proc.communicate.side_effect = [
            subprocess.TimeoutExpired(["docker"], 0.1),
            subprocess.TimeoutExpired(["docker"], 5),
            (b"", b""),
        ]
        with (
            mock.patch.object(docker.subprocess, "Popen", return_value=proc),
            mock.patch.object(docker.subprocess, "run", return_value=completed(1)),
            self.assertRaises(subprocess.TimeoutExpired),
        ):
            docker._run_create_supervised(["docker", "create"], 0.1, lambda _pid: None)
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()
        self.assertEqual([call.kwargs["timeout"] for call in proc.communicate.call_args_list], [0.1, 5, 5])

    def test_windows_supervised_create_terminates_the_process_tree(self) -> None:
        proc = mock.Mock(pid=123)
        with mock.patch.object(docker.subprocess, "run", return_value=completed(0)) as run:
            docker._terminate_create_tree(proc, windows=True)
        self.assertEqual(run.call_args.args[0], ["taskkill", "/PID", "123", "/T", "/F"])
        self.assertEqual(run.call_args.kwargs["timeout"], 5)
        proc.terminate.assert_not_called()
        proc.kill.assert_not_called()

    def test_windows_process_tree_failure_falls_back_to_terminating_helper(self) -> None:
        proc = mock.Mock(pid=123)
        with mock.patch.object(docker.subprocess, "run", return_value=completed(1)):
            docker._terminate_create_tree(proc, windows=True)
        proc.terminate.assert_called_once()

    def test_windows_process_tree_command_error_falls_back_to_terminating_helper(self) -> None:
        proc = mock.Mock(pid=123)
        with mock.patch.object(docker.subprocess, "run", side_effect=OSError("taskkill missing")):
            docker._terminate_create_tree(proc, windows=True)
        proc.terminate.assert_called_once()

    def test_posix_process_group_failure_falls_back_to_terminating_helper(self) -> None:
        proc = mock.Mock(pid=123)
        with mock.patch.object(docker.os, "killpg", side_effect=OSError("gone"), create=True):
            docker._terminate_create_tree(proc, windows=False)
        proc.terminate.assert_called_once()

    def test_supervised_create_closes_pipes_if_force_kill_still_times_out(self) -> None:
        proc = mock.Mock()
        proc.stdin = mock.Mock()
        proc.stdout = mock.Mock()
        proc.stderr = mock.Mock()
        stdin = proc.stdin
        proc.communicate.side_effect = [
            subprocess.TimeoutExpired(["docker"], 0.1),
            subprocess.TimeoutExpired(["docker"], 5),
            subprocess.TimeoutExpired(["docker"], 5, output=b"partial", stderr=b"errors"),
        ]
        with (
            mock.patch.object(docker.subprocess, "Popen", return_value=proc),
            mock.patch.object(docker.subprocess, "run", return_value=completed(0)),
            self.assertRaises(subprocess.TimeoutExpired) as raised,
        ):
            docker._run_create_supervised(["docker", "create"], 0.1, lambda _pid: None)
        self.assertEqual(raised.exception.output, b"partial")
        stdin.close.assert_called_once()
        proc.stdout.close.assert_called_once()
        proc.stderr.close.assert_called_once()

    def test_supervised_create_closes_helper_after_pid_callback_fails(self) -> None:
        proc = mock.Mock()
        proc.stdin = mock.Mock()
        proc.stdout = mock.Mock()
        proc.stderr = mock.Mock()
        proc.wait.return_value = 0
        with (
            mock.patch.object(docker.subprocess, "Popen", return_value=proc),
            self.assertRaisesRegex(OSError, "state unavailable"),
        ):
            docker._run_create_supervised(
                ["docker", "create"], 1, lambda _pid: (_ for _ in ()).throw(OSError("state unavailable"))
            )
        proc.terminate.assert_called_once()
        self.assertEqual(proc.stdin.close.call_count, 2)
        proc.stdout.close.assert_called_once()
        proc.stderr.close.assert_called_once()

    def test_supervised_create_handles_callback_failure_without_open_helper_pipes(self) -> None:
        proc = mock.Mock(stdin=None, stdout=None, stderr=None)
        proc.wait.return_value = 0
        with (
            mock.patch.object(docker.subprocess, "Popen", return_value=proc),
            self.assertRaisesRegex(OSError, "state unavailable"),
        ):
            docker._run_create_supervised(
                ["docker", "create"], 1, lambda _pid: (_ for _ in ()).throw(OSError("state unavailable"))
            )
        proc.terminate.assert_called_once()
        proc.wait.assert_called_once_with(timeout=5)

    def test_recoverable_create_refuses_to_call_docker_when_start_state_cannot_be_saved(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(docker, "_run_captured") as run,
        ):
            with self.assertRaisesRegex(docker.DockerError, "pending Docker create state"):
                docker.run_container(
                    ["docker", "run", "fixture"],
                    log_path=Path(tmp) / "log",
                    recoverable_review=(None, "fluffle-r1"),
                    on_create_started=lambda: (_ for _ in ()).throw(OSError("state unavailable")),
                )
        run.assert_not_called()

    def test_recoverable_create_keeps_cleanup_pending_when_settled_state_cannot_be_saved(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(docker, "_run_captured", return_value=completed(stdout="container-id")),
        ):
            with self.assertRaisesRegex(docker.CleanupPendingError, "settled Docker create state"):
                docker.run_container(
                    ["docker", "run", "fixture"],
                    log_path=Path(tmp) / "log",
                    recoverable_review=(None, "fluffle-r1"),
                    on_create_settled=lambda: (_ for _ in ()).throw(OSError("state unavailable")),
                )

    def test_unconfirmed_quota_cleanup_preserves_exit_code(self) -> None:
        args = ["docker", "run", "--rm", "fixture"]
        proc = mock.Mock()
        proc.stdout = io.StringIO("")
        proc.wait.return_value = 75
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(docker, "_run_captured", return_value=completed(stdout="container-id")),
            mock.patch.object(docker.subprocess, "Popen", return_value=proc),
            mock.patch.object(docker, "remove_review_container", return_value=False),
        ):
            with self.assertRaises(docker.CleanupPendingError) as caught:
                docker.run_container(args, log_path=Path(tmp) / "log", recoverable_review=(None, "fluffle-r1"))
        self.assertEqual(caught.exception.exit_code, 75)

    def test_restrict_directory_skips_chmod_on_windows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(docker, "os", mock.Mock(name="nt_os")) as platform:
            platform.name = "nt"
            with mock.patch.object(platform, "chmod") as chmod:
                docker.restrict_directory(Path(tmp) / "private")
            chmod.assert_not_called()

    def test_pin_target_captures_docker_host_and_tls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            certs = Path(tmp) / "certs"
            certs.mkdir()
            for name in ("ca", "cert", "key"):
                (certs / f"{name}.pem").touch()
            calls: list[list[str]] = []

            def run(args: list[str], **kwargs: object):
                calls.append(args)
                if args[1:3] == ["context", "export"]:
                    Path(args[-1]).write_bytes(b"context")
                return completed(0)

            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "DOCKER_HOST": "tcp://docker.example:2376",
                        "DOCKER_CONTEXT": "ignored-context",
                        "DOCKER_TLS": "1",
                        "DOCKER_TLS_VERIFY": "",
                        "DOCKER_CERT_PATH": str(certs),
                    },
                ),
                mock.patch.object(docker, "_run_captured", side_effect=run),
            ):
                target = docker.pin_target(None, Path(tmp) / "state", "request-2", "run-2")
            self.assertIn("host=tcp://docker.example:2376", calls[0][-1])
            self.assertIn("skip-tls-verify=true", calls[0][-1])
            self.assertEqual(calls[-1][1:4], ["context", "rm", "--force"])
            self.assertEqual(target.context, "fluffle-run-2")
            docker.release_target(target)

    def test_pin_target_handles_missing_unverified_tls_files_and_missing_client_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            calls: list[list[str]] = []

            def run(args: list[str], **kwargs: object):
                calls.append(args)
                if args[1:3] == ["context", "export"]:
                    Path(args[-1]).write_bytes(b"context")
                return completed()

            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "DOCKER_HOST": "tcp://docker.example:2376",
                        "DOCKER_TLS": "1",
                        "DOCKER_TLS_VERIFY": "",
                        "DOCKER_CERT_PATH": str(Path(tmp) / "missing"),
                        "DOCKER_CONFIG": str(Path(tmp) / "no-client-config"),
                    },
                ),
                mock.patch.object(docker, "_run_captured", side_effect=run),
            ):
                target = docker.pin_target(None, Path(tmp) / "state", "request-1", "run-1")
            self.assertIn("skip-tls-verify=true", calls[0][-1])
            docker.release_target(target)

    def test_pin_target_rejects_unreadable_client_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client_config = Path(tmp) / "docker-client"
            client_config.mkdir()
            (client_config / "config.json").write_text("{", encoding="utf-8", newline="\n")

            def run(args: list[str], **kwargs: object):
                if args[1:3] == ["context", "export"]:
                    Path(args[-1]).write_bytes(b"context")
                return completed()

            with (
                mock.patch.dict(os.environ, {"DOCKER_CONFIG": str(client_config)}),
                mock.patch.object(docker, "_run_captured", side_effect=run),
            ):
                with self.assertRaisesRegex(docker.DockerError, "client proxy settings"):
                    docker.pin_target("ctx", Path(tmp) / "state", "request-1", "run-1")

    def test_active_context_names_the_daemon_a_review_starts_on(self) -> None:
        self.assertEqual(docker.active_context("explicit"), "explicit")
        with mock.patch.dict(docker.os.environ, {"DOCKER_HOST": "unix:///fixture.sock"}) as env:
            env.pop("DOCKER_CONTEXT", None)
            self.assertIsNone(docker.active_context(None))
            # The Docker CLI prefers DOCKER_HOST when both are set.
            env["DOCKER_CONTEXT"] = "desktop"
            self.assertIsNone(docker.active_context(None))
            del env["DOCKER_HOST"]
            self.assertEqual(docker.active_context(None), "desktop")
        with mock.patch.dict(docker.os.environ, clear=False) as env, mock.patch.object(docker, "_run_captured") as show:
            env.pop("DOCKER_HOST", None)
            env.pop("DOCKER_CONTEXT", None)
            for outcome, expected in (
                (completed(stdout="desktop\n"), "desktop"),
                (completed(1, stderr="no context"), None),
                (completed(stdout="  "), None),
                (docker.subprocess.TimeoutExpired("docker", 5), None),
                (docker.DockerError("missing"), None),
            ):
                show.side_effect = [outcome]
                self.assertEqual(docker.active_context(None), expected)
            show.assert_called_with(["docker", "context", "show"], timeout=5)

    def test_recoverable_container_cleans_up_if_attach_cannot_start(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(docker, "_run_captured", return_value=completed(stdout="container-id")),
            mock.patch.object(docker.subprocess, "Popen", side_effect=PermissionError),
            mock.patch.object(docker, "remove_review_container") as remove,
        ):
            with self.assertRaises(PermissionError):
                docker.run_container(
                    ["docker", "run", "fixture"], log_path=Path(tmp) / "log", recoverable_review=(None, "fluffle-r1")
                )
        remove.assert_called_once_with(None, "fluffle-r1")

    def test_removing_an_orphan_confirms_absence_with_an_exact_name(self) -> None:
        cases = (
            ([completed()], True),
            ([completed(1), completed()], True),
            ([completed(1), completed(stdout="container-id")], False),
            ([completed(1), completed(1)], False),
            ([subprocess.TimeoutExpired("docker", 5)], False),
        )
        for replies, expected in cases:
            with self.subTest(replies=replies), mock.patch.object(docker, "_run_captured", side_effect=replies) as run:
                self.assertEqual(docker.remove_review_container("ctx", "fluffle-r1"), expected)
                run.assert_any_call(["docker", "--context", "ctx", "rm", "--force", "fluffle-r1"], timeout=5)
                if len(replies) == 2:
                    self.assertEqual(run.call_args.args[0][-2:], ["--filter", "name=^/fluffle-r1$"])

    def test_uncertain_create_is_fenced_or_removed_by_its_original_id(self) -> None:
        for replies, expected in (
            ([completed(), completed(stdout="fence-id")], True),
            ([completed(), completed(1, stderr="name already in use")], False),
            ([completed(stdout="old-id \n"), completed()], True),
            ([completed(stdout="old-id \n"), completed(1)], False),
            ([completed(stdout="fence-id true\n")], True),
            ([completed(1)], False),
            ([subprocess.TimeoutExpired("docker", 5)], False),
            ([completed(), subprocess.TimeoutExpired("docker", 5)], False),
        ):
            with self.subTest(replies=replies), mock.patch.object(docker, "_run_captured", side_effect=replies) as run:
                self.assertEqual(docker.settle_uncertain_create("ctx", "fluffle-r1"), expected)
                listing = run.call_args_list[0].args[0]
                self.assertIn("name=^/fluffle-r1$", listing)
                self.assertIn("--no-trunc", listing)
                if len(replies) == 2:
                    second = run.call_args_list[1].args[0]
                    if replies[0].stdout:
                        self.assertEqual(second[-3:], ["rm", "--force", "old-id"])
                    else:
                        self.assertIn("fluffle-r1", second)
                        self.assertIn("io.fluffle.create-fence=true", second)
                        self.assertIn("--pull=never", second)
                        self.assertIn("--entrypoint=/bin/false", second)
                        self.assertNotIn("--mount", second)

    def test_supervised_create_client_failure_does_not_mark_creation_settled(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(docker, "_run_create_supervised", return_value=completed(1, stderr="connection reset")),
            mock.patch.object(docker, "remove_review_container") as remove,
            self.assertRaisesRegex(docker.CreatePendingError, "connection reset"),
        ):
            settled = mock.Mock()
            docker.run_container(
                ["docker", "run", "fixture"],
                log_path=Path(tmp) / "log",
                recoverable_review=(None, "fluffle-r1"),
                on_create_process=mock.Mock(),
                on_create_settled=settled,
            )
        settled.assert_not_called()
        remove.assert_not_called()

    def test_review_container_presence_is_exact_and_conservative(self) -> None:
        for result, expected in (
            (completed(stdout="container-id\n"), True),
            (completed(stdout=""), False),
            (completed(1), None),
            (subprocess.TimeoutExpired("docker", 5), None),
        ):
            patcher = (
                mock.patch.object(docker, "_run_captured", side_effect=result)
                if isinstance(result, BaseException)
                else mock.patch.object(docker, "_run_captured", return_value=result)
            )
            with patcher:
                self.assertEqual(docker.review_container_present("ctx", "fluffle-r1"), expected)

    def test_stop_container_reports_whether_docker_confirmed_it(self) -> None:
        with mock.patch.object(docker, "_run_captured", return_value=completed(0)) as run:
            self.assertTrue(docker.stop_container("ctx", "c1"))
        self.assertIn("stop", run.call_args.args[0])
        with mock.patch.object(docker, "_run_captured", return_value=completed(1)):
            self.assertFalse(docker.stop_container("ctx", "c1"))

    def test_stop_container_caps_its_own_request_time(self) -> None:
        with mock.patch.object(docker, "_run_captured", return_value=completed(0)) as run:
            docker.stop_container("ctx", "c1")
        self.assertEqual(run.call_args.kwargs["timeout"], docker.STOP_TIMEOUT_SECONDS)


if __name__ == "__main__":
    unittest.main()

"""The review API key reaches the runner only as a private read-only file, never in argv, env, or state.

Docker is never called. A canary key is assembled at run time so no secret-shaped string is stored.
"""

from __future__ import annotations

import contextlib
import io
import os
import signal
import stat
import sys
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from fluffle import cli, docker, review
from fluffle.config import ConfigError
from fluffle.state import State
from tests.support import Workspace
from tests.test_cli_commands import run


def canary() -> str:
    return "-".join(("canary", "key", uuid.uuid4().hex))


class Launch:
    """Stand in for docker.run_container: record the command and what the mounted key file held."""

    def __init__(self, result: int | BaseException = 0) -> None:
        self.result = result
        self.commands: list[list[str]] = []
        self.key_files: list[Path] = []
        self.contents: list[str] = []
        self.modes: list[int] = []

    def __call__(self, cmd: list[str], log_path: Path | None = None, **_options) -> int:
        self.commands.append(cmd)
        source = next(
            spec.split(",source=", 1)[1].split(",target=", 1)[0]
            for spec in cmd
            if spec.endswith(f",target={docker.API_KEY_TARGET},readonly")
        )
        path = Path(source)
        self.key_files.append(path)
        self.contents.append(path.read_text(encoding="utf-8"))
        self.modes.append(stat.S_IMODE(path.stat().st_mode))
        self.modes.append(stat.S_IMODE(path.parent.stat().st_mode))
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text("Review CLI version: 0.9.7\nreview output\n", encoding="utf-8")
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class ApiKeyReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.key = canary()
        self.repo = str(self.ws.root / "projects/app")
        os.environ.pop(review.API_KEY_ENV, None)

    def review(self, *args: str, launch: Launch | None = None, stdin: str | None = None):
        launch = launch or Launch()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(docker, "build_image"))
            stack.enter_context(mock.patch.object(docker, "run_container", side_effect=launch))
            stack.enter_context(mock.patch.object(docker, "stop_container", return_value=True))
            if stdin is not None:
                stack.enter_context(mock.patch.object(review.sys, "stdin", io.StringIO(stdin)))
            rc, cap = run(self.ws.argv("review", self.repo, *args))
        return rc, cap, launch

    def assert_key_nowhere(self, launch: Launch, cap) -> None:
        self.assertEqual(launch.contents, [self.key + "\n"])
        (command,) = launch.commands
        self.assertFalse(any(self.key in arg for arg in command), "the key is in the docker argv")
        env = [command[i + 1] for i, arg in enumerate(command) if arg == "-e"]
        self.assertIn(f"CODERABBIT_API_KEY_FILE={docker.API_KEY_TARGET}", env)
        self.assertFalse(any(self.key in value for value in env), "the key is in the container environment")
        self.assertNotIn("--api-key", command)
        self.assertNotIn(self.key, cap.text + cap.errtext)
        for path in self.ws.state_dir.rglob("*"):
            if path.is_file():
                self.assertNotIn(self.key.encode(), path.read_bytes(), f"the key was written to {path}")
        self.assertFalse(launch.key_files[0].exists())
        self.assertFalse(launch.key_files[0].parent.exists())
        # Beside the profile credentials, which every working Docker setup can already mount.
        self.assertEqual(launch.key_files[0].parent.parent, self.ws.state.api_keys_dir)
        if os.name == "posix":
            self.assertEqual(launch.modes, [0o600, 0o700])

    def key_file(self, text: str, name: str = "key.txt") -> Path:
        path = self.ws.base / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_key_file_is_mounted_read_only_and_never_reaches_argv_env_or_state(self) -> None:
        rc, cap, launch = self.review("--api-key-file", str(self.key_file(self.key + "\n")))
        self.assertEqual(rc, 0, cap.errtext)
        self.assert_key_nowhere(launch, cap)
        self.assertEqual(len(self.ws.state.read_runs()), 1)

    def test_key_file_option_before_the_repository_and_in_equals_form(self) -> None:
        path = self.key_file(self.key)
        for argv in (
            ["review", "--api-key-file", str(path), self.repo],
            ["review", self.repo, f"--api-key-file={path}"],
        ):
            with self.subTest(argv=argv):
                args = cli.parse_argv(self.ws.argv(*argv))
                self.assertEqual(args.api_key_file, str(path))
                self.assertEqual(args.review_args, [])
        with self.assertRaisesRegex(ConfigError, "--api-key-file needs a value"):
            cli.parse_argv(self.ws.argv("review", self.repo, "--api-key-file"))

    def test_key_from_standard_input(self) -> None:
        rc, cap, launch = self.review("--api-key-file", "-", stdin=f"  {self.key}\n")
        self.assertEqual(rc, 0, cap.errtext)
        self.assert_key_nowhere(launch, cap)

    def test_key_from_the_environment(self) -> None:
        with mock.patch.dict(os.environ, {review.API_KEY_ENV: self.key}):
            rc, cap, launch = self.review()
        self.assertEqual(rc, 0, cap.errtext)
        self.assert_key_nowhere(launch, cap)

    def test_inline_key_is_refused_before_any_key_is_read_or_container_started(self) -> None:
        key_file = str(self.key_file(self.key))
        cases = (
            ("--api-key", self.key),
            (f"--api-key={self.key}",),
            ("--", "--api-key", self.key),
            ("--dry-run", "--api-key", self.key),
            ("--api-key",),
            ("--api-key-file", key_file, "--api-key", self.key),
            ("--api-key-file", "-", f"--api-key={self.key}"),
        )
        for args in cases:
            stdin = io.StringIO(canary())
            with (
                self.subTest(args=args),
                mock.patch.object(review.sys, "stdin", stdin),
                mock.patch.object(docker, "build_image") as build,
                mock.patch.object(docker, "run_container") as launch,
                mock.patch.object(State, "api_key_file") as created,
            ):
                rc, cap = run(self.ws.argv("review", self.repo, *args))
            self.assertEqual(rc, 2)
            self.assertIn("--api-key is not supported", cap.errtext)
            for alternative in ("--api-key-file PATH", "--api-key-file - (standard input)", review.API_KEY_ENV):
                self.assertIn(alternative, cap.errtext)
            self.assertNotIn(self.key, cap.text + cap.errtext)
            self.assertEqual(stdin.tell(), 0, "the key was read from standard input before the refusal")
            build.assert_not_called()
            launch.assert_not_called()
            created.assert_not_called()
        self.assertEqual(self.ws.state.read_runs(), [])

    def test_linux_hosts_warn_that_the_key_is_in_the_process_list(self) -> None:
        for shares, expected in ((True, 1), (False, 0)):
            with self.subTest(linux=shares), mock.patch.object(review, "host_shares_process_list", return_value=shares):
                rc, cap, _launch = self.review("--api-key-file", str(self.key_file(self.key)))
                self.assertEqual(rc, 0, cap.errtext)
                self.assertEqual(cap.errtext.count(review.API_KEY_PROCESS_LIST_WARNING), expected)
                self.assertNotIn(self.key, cap.errtext)
        with mock.patch.object(review, "host_shares_process_list", return_value=True):
            with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container", return_value=0):
                rc, cap = run(self.ws.argv("review", self.repo))
            self.assertEqual(rc, 0, cap.errtext)
            self.assertNotIn("process list", cap.errtext)
            rc, cap = run(
                self.ws.argv("review", self.repo, "--dry-run", "--api-key-file", str(self.key_file(self.key)))
            )
            self.assertEqual(rc, 0, cap.errtext)
            self.assertNotIn("process list", cap.errtext)
        warning = review.API_KEY_PROCESS_LIST_WARNING
        self.assertEqual(len(warning.splitlines()), 1)
        self.assertIn("fluffle login PROFILE", warning)
        # Docker Desktop on macOS and Windows runs containers in a separate VM.
        self.assertIs(review.host_shares_process_list(), sys.platform.startswith("linux"))

    def test_dry_run_shows_the_mount_but_creates_no_key_file(self) -> None:
        with mock.patch.object(State, "api_key_file") as created:
            rc, cap = run(
                self.ws.argv("review", self.repo, "--dry-run", "--api-key-file", str(self.key_file(self.key)))
            )
        self.assertEqual(rc, 0, cap.errtext)
        created.assert_not_called()
        self.assertNotIn(self.key, cap.text + cap.errtext)
        self.assertIn(f"CODERABBIT_API_KEY_FILE={docker.API_KEY_TARGET}", cap.text)
        self.assertIn(str(docker.API_KEY_DRY_RUN_SOURCE), cap.text)

    def test_no_key_means_no_mount(self) -> None:
        rc, cap = run(self.ws.argv("review", self.repo, "--dry-run"))
        self.assertEqual(rc, 0, cap.errtext)
        self.assertNotIn("CODERABBIT_API_KEY_FILE", cap.text)

    def test_key_file_is_removed_after_failure_and_interrupt(self) -> None:
        for result, expected in ((docker.DockerError("offline"), 1), (KeyboardInterrupt(), 130), (7, 7)):
            with self.subTest(result=type(result).__name__):
                rc, cap, launch = self.review("--api-key-file", str(self.key_file(self.key)), launch=Launch(result))
                self.assertEqual(rc, expected, cap.errtext)
                self.assertFalse(launch.key_files[0].parent.exists())

    def test_unusable_key_sources_are_refused_with_a_next_step(self) -> None:
        directory = self.ws.base / "folder"
        directory.mkdir()
        cases = [
            (["--api-key-file", str(self.ws.base / "missing.txt")], "does not exist. Check the path"),
            (["--api-key-file", str(self.key_file(" \n", "empty.txt"))], "is empty. Put the CodeRabbit API key in it"),
            (
                ["--api-key-file", str(self.key_file("one\ntwo\n", "lines.txt"))],
                "one CodeRabbit API key on a single line",
            ),
            (["--api-key-file", str(self.key_file("tab\there", "tab.txt"))], "on a single line"),
            (["--api-key-file", str(directory)], "Make it a readable UTF-8 file"),
            (["--api-key="], "--api-key is not supported"),
        ]
        bad_bytes = self.ws.base / "binary.txt"
        bad_bytes.write_bytes(b"\xff\xfe")
        cases.append((["--api-key-file", str(bad_bytes)], "it is not readable text"))
        for args, message in cases:
            with self.subTest(args=args), mock.patch.object(docker, "run_container") as launch:
                rc, cap = run(self.ws.argv("review", self.repo, *args))
                self.assertEqual(rc, 2)
                self.assertIn(message, cap.errtext)
                launch.assert_not_called()
        with mock.patch.dict(os.environ, {review.API_KEY_ENV: ""}), mock.patch.object(docker, "run_container"):
            rc, cap = run(self.ws.argv("review", self.repo))
        self.assertEqual(rc, 2)
        self.assertIn(f"{review.API_KEY_ENV} is empty", cap.errtext)

    def test_read_error_without_a_reason_still_names_the_next_step(self) -> None:
        with mock.patch.object(Path, "read_text", side_effect=OSError()):
            with self.assertRaisesRegex(ConfigError, "it is not readable text. Make it a readable UTF-8 file"):
                review.read_api_key(str(self.ws.base / "any.txt"))
        self.assertEqual(review.read_api_key("-", io.StringIO(self.key)), self.key)
        self.assertIsNone(review.read_api_key(None))


class ApiKeyBatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.jobs = self.ws.base / "jobs.txt"
        self.jobs.write_text(f"{self.ws.root / 'projects/app'} --agent\n", encoding="utf-8")
        os.environ.pop(review.API_KEY_ENV, None)

    def test_batch_reads_the_key_once_and_passes_it_to_every_job(self) -> None:
        key = canary()
        with (
            mock.patch.object(review.sys, "stdin", io.StringIO(key)),
            mock.patch.object(review, "run_review", return_value=0) as run_review,
        ):
            rc, cap = run(self.ws.argv("batch", str(self.jobs), "--api-key-file", "-"))
        self.assertEqual(rc, 0, cap.errtext)
        self.assertEqual(run_review.call_args.kwargs["api_key"], key)
        self.assertNotIn(key, " ".join(run_review.call_args.kwargs["review_args"]))

    def test_batch_warns_once_on_linux(self) -> None:
        repo = self.ws.root / "projects/app"
        self.jobs.write_text(f"{repo} --agent\n{repo} --uncommitted\n", encoding="utf-8")
        with (
            mock.patch.dict(os.environ, {review.API_KEY_ENV: canary()}),
            mock.patch.object(review, "host_shares_process_list", return_value=True),
            mock.patch.object(review, "run_review", return_value=0) as run_review,
        ):
            rc, cap = run(self.ws.argv("batch", str(self.jobs)))
        self.assertEqual(rc, 0, cap.errtext)
        self.assertEqual(run_review.call_count, 2)
        self.assertEqual(cap.errtext.count(review.API_KEY_PROCESS_LIST_WARNING), 1)

    def test_a_jobs_file_with_an_inline_key_is_refused_before_any_job_runs(self) -> None:
        key = canary()
        repo = self.ws.root / "projects/app"
        for line in (f"{repo} --agent --api-key {key}", f"{repo} --profile team-a --api-key={key}"):
            self.jobs.write_text(f"{repo} --agent\n{line}\n", encoding="utf-8")
            with self.subTest(line=line.split()[-1][:9]), mock.patch.object(review, "run_review") as run_review:
                rc, cap = run(self.ws.argv("batch", str(self.jobs)))
            self.assertEqual(rc, 2)
            self.assertIn("jobs line 2: --api-key is not supported", cap.errtext)
            self.assertIn("--api-key-file PATH", cap.errtext)
            self.assertNotIn(key, cap.text + cap.errtext)
            run_review.assert_not_called()


class ApiKeyFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.state = self.ws.state

    def test_sigterm_interrupts_the_review_and_the_handler_is_restored(self) -> None:
        before = signal.getsignal(signal.SIGTERM)
        with self.state.api_key_file(canary()) as path:
            self.assertTrue(path.is_file())
            handler = signal.getsignal(signal.SIGTERM)
            self.assertIsNot(handler, before)
            with self.assertRaises(KeyboardInterrupt):
                handler(signal.SIGTERM, None)  # type: ignore[operator]
        self.assertIs(signal.getsignal(signal.SIGTERM), before)
        self.assertFalse(path.parent.exists())

    def test_worker_threads_leave_signal_handlers_alone(self) -> None:
        before = signal.getsignal(signal.SIGTERM)
        seen: list[object] = []

        def worker() -> None:
            with self.state.api_key_file(canary()) as path:
                seen.append(path.is_file())
            seen.append(path.parent.exists())

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        self.assertEqual(seen, [True, False])
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_run_review_refuses_an_inline_key_from_any_caller(self) -> None:
        key = canary()
        for args in (["--agent", "--api-key", key], ["--agent", f"--api-key={key}"]):
            with (
                self.subTest(form=args[-1][:9]),
                mock.patch.object(review, "_run_review") as inner,
                mock.patch.object(State, "api_key_file") as created,
            ):
                with self.assertRaisesRegex(ConfigError, "--api-key is not supported") as raised:
                    review.run_review(mock.Mock(), self.state, review_args=args, dry_run=False, api_key=canary())
                self.assertNotIn(key, str(raised.exception))
                inner.assert_not_called()
                created.assert_not_called()


class ApiKeySweepTests(unittest.TestCase):
    """A hard kill cannot run cleanup, so the next review removes stale key folders."""

    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.state = self.ws.state
        self.state.api_keys_dir.mkdir(parents=True)

    def leftover(self, name: str, *, age: float, folder: bool = True) -> Path:
        path = self.state.api_keys_dir / name
        if folder:
            path.mkdir()
            (path / "api-key").write_text(canary() + "\n", encoding="utf-8")
        else:
            path.write_text("stray", encoding="utf-8")
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))
        return path

    def test_next_review_removes_old_folders_of_dead_reviews_only(self) -> None:
        dead_old = self.leftover("999999-aa", age=2 * 3600)
        stray_old = self.leftover("not-a-pid", age=2 * 3600, folder=False)
        live_old = self.leftover(f"{os.getpid()}-bb", age=2 * 3600)
        dead_recent = self.leftover("999998-cc", age=60)
        alive = {os.getpid()}
        with (
            mock.patch("fluffle.state.pid_alive", side_effect=lambda pid: pid in alive),
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0),
        ):
            rc, cap = run(self.ws.argv("review", str(self.ws.root / "projects/app")))
        self.assertEqual(rc, 0, cap.errtext)
        self.assertFalse(dead_old.exists())
        self.assertFalse(stray_old.exists())
        self.assertTrue(live_old.exists(), "a long --wait review keeps its key")
        self.assertTrue(dead_recent.exists())

    @unittest.skipIf(os.name == "nt", "utime cannot leave symlinks unfollowed on Windows")
    def test_symlinks_are_removed_without_following_them(self) -> None:
        target = self.ws.base / "elsewhere"
        target.mkdir()
        (target / "keep.txt").write_text("keep", encoding="utf-8")
        link = self.state.api_keys_dir / "999997-dd"
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError:  # Windows without symlink rights
            self.skipTest("symbolic links are not available")
        stamp = time.time() - 2 * 3600
        os.utime(link, (stamp, stamp), follow_symlinks=False)
        with mock.patch("fluffle.state.pid_alive", return_value=False):
            self.state.sweep_api_keys()
        self.assertFalse(link.is_symlink())
        self.assertTrue((target / "keep.txt").is_file())

    def test_a_failed_removal_warns_and_a_missing_folder_is_fine(self) -> None:
        self.leftover("999996-ee", age=2 * 3600)
        err = io.StringIO()
        with (
            mock.patch("fluffle.state.pid_alive", return_value=False),
            mock.patch("fluffle.state.shutil.rmtree", side_effect=PermissionError("denied")),
            contextlib.redirect_stderr(err),
        ):
            self.state.sweep_api_keys()
        self.assertIn("could not remove a leftover API key folder", err.getvalue())
        State(self.ws.base / "no-state").sweep_api_keys()
        self.assertFalse((self.ws.base / "no-state").exists())

    def test_dry_run_does_not_sweep(self) -> None:
        with mock.patch.object(State, "sweep_api_keys") as sweep:
            rc, _ = run(self.ws.argv("review", str(self.ws.root / "projects/app"), "--dry-run"))
        self.assertEqual(rc, 0)
        sweep.assert_not_called()


if __name__ == "__main__":
    unittest.main()

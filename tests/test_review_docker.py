"""Repository selection, hardened container arguments, quota refusal, and result recording.

Docker is never called: build and run are patched, so these tests run on any OS without Docker.
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Iterator
from pathlib import Path
from unittest import mock

from fluffle import docker, review
from fluffle.config import ConfigError, parse_config
from fluffle.state import State
from tests.support import toml_settings


def _git_init(path: Path, *, commit: bool) -> None:
    """Create a real Git repository. Fixtures need a genuine HEAD, which the runner checks."""
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    if commit:
        # A commit can start a detached `git gc --auto` or maintenance run inside .git. Tests delete .git
        # while that process may still be writing, so disable it for fixtures.
        subprocess.run(
            [
                "git",
                "-C",
                str(path),
                "-c",
                "gc.auto=0",
                "-c",
                "maintenance.auto=false",
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "init",
            ],
            check=True,
        )


def _remove_git_repo(path: Path) -> None:
    """Remove a Git fixture whose object files may be read-only on Windows."""

    def make_writable(function, target, _error) -> None:
        # A background process may remove an entry while the tree is being deleted; a vanished entry is done.
        with contextlib.suppress(FileNotFoundError):
            Path(target).chmod(0o700)
            function(target)

    shutil.rmtree(path, onerror=make_writable)


class Fixture:
    def __init__(self, test: unittest.TestCase) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.code = self.base / "code"
        self.repo = self.code / "projects" / "app"
        self.repo.mkdir(parents=True)
        _git_init(self.repo, commit=True)
        self.conf = self.base / "config.toml"
        self.conf.write_text(
            toml_settings(f"root {self.code}\nprofile team-a 3\nprofile team-b 2\nrepo projects/app team-a\n"),
            encoding="utf-8",
        )
        self.config = parse_config(self.conf)
        self.state = State(self.base / "state")
        self.source = self.base / "source"
        self.source.mkdir()
        (self.source / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8", newline="\n")


class SelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = Fixture(self)

    def test_maps_repository_to_its_profile(self) -> None:
        sel = review.select_repo(self.fx.config, str(self.fx.repo))
        self.assertEqual(sel.rel, "projects/app")
        self.assertEqual(sel.profile, "team-a")

    def test_override_applies_only_to_mapped_repositories(self) -> None:
        sel = review.select_repo(self.fx.config, str(self.fx.repo), "team-b")
        self.assertEqual(sel.profile, "team-b")
        with self.assertRaises(ConfigError):
            review.select_repo(self.fx.config, str(self.fx.repo), "no-such-profile")

    def test_unmapped_repository_is_refused(self) -> None:
        other = self.fx.code / "projects" / "other"
        (other / ".git").mkdir(parents=True)
        with self.assertRaises(ConfigError):
            review.select_repo(self.fx.config, str(other))

    def test_repository_outside_root_is_refused(self) -> None:
        outside = self.fx.base / "elsewhere"
        (outside / ".git").mkdir(parents=True)
        with self.assertRaises(ConfigError):
            review.select_repo(self.fx.config, str(outside))

    def test_directory_without_git_is_refused(self) -> None:
        plain = self.fx.code / "projects" / "plain"
        plain.mkdir(parents=True)
        with self.assertRaises(ConfigError):
            review.select_repo(self.fx.config, str(plain))

    def test_worktree_style_git_file_is_accepted(self) -> None:
        wt = self.fx.code / "projects" / "wt"
        wt.mkdir(parents=True)
        (wt / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8", newline="\n")
        self.fx.conf.write_text(
            toml_settings(f"root {self.fx.code}\nprofile team-a 3\nrepo projects/wt team-a\n"),
            encoding="utf-8",
            newline="\n",
        )
        config = parse_config(self.fx.conf)
        self.assertEqual(review.select_repo(config, str(wt)).profile, "team-a")


class WorktreeTests(unittest.TestCase):
    def test_linked_worktree_resolves_to_main_git_dir_read_only(self) -> None:
        import tempfile as tf

        from fluffle.review import git_common_dir

        with tf.TemporaryDirectory() as tmp:
            main = Path(tmp) / "main"
            main.mkdir()
            _git_init(main, commit=True)
            wt = Path(tmp) / "wt"
            subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", str(wt)], check=True)
            common = git_common_dir(wt, Path(tmp))
            self.assertEqual(common.resolve(), (main / ".git").resolve())
            self.assertIsNone(git_common_dir(main, Path(tmp)))
            cmd = docker.review_command(
                context=None,
                image="img",
                auth_home=Path(tmp) / "a",
                review_dir=Path(tmp) / "r",
                repo=wt,
                profile="p",
                limit=3,
                wait=False,
                request_id="x",
                review_args=[],
                extra_mounts=[common],
            )
            mounts = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--mount"]
            self.assertTrue(any(f"target={common}" in m and m.endswith(",readonly") for m in mounts))


class ContainerArgsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = Fixture(self)

    def build(self, **overrides) -> list[str]:
        kwargs = dict(
            context=None,
            image="img",
            auth_home=self.fx.state.auth_home("team-a"),
            review_dir=self.fx.state.review_dir("team-a"),
            repo=self.fx.repo,
            profile="team-a",
            limit=3,
            wait=False,
            request_id="rid",
            review_args=["--uncommitted"],
        )
        kwargs.update(overrides)
        return docker.review_command(**kwargs)

    def test_mirrored_checkout_rebases_only_absolute_directory_options(self) -> None:
        for options, expected in (
            (["--dir", "/repo/src"], ["--dir", "./src"]),
            (["--dir=/repo/lib"], ["--dir=./lib"]),
            (["--dir=lib", "--agent"], ["--dir=lib", "--agent"]),
        ):
            original = options.copy()
            cmd = self.build(mirror_checkout=True, extra_mounts=[self.fx.base / ".git"], review_args=options)
            self.assertEqual(cmd[cmd.index("review") + 1 :], expected)
            self.assertEqual(options, original)
            self.assertIn("FLUFFLE_CHECKOUT=/fluffle-tree/" + self.fx.repo.as_posix().lstrip("/"), cmd)
            self.assertIn(f"type=bind,source={self.fx.repo},target=/repo,readonly", cmd)

    def test_mirrored_targets_use_the_names_on_disk(self) -> None:
        # A root typed in another letter case must not separate the checkout from its Git directory.
        repo, git = self.fx.repo, self.fx.base / ".git"
        typed = repo.with_name(repo.name.swapcase())
        names = {typed: repo}
        with mock.patch.object(docker, "spelled_on_disk", side_effect=lambda path: names.get(path, path)):
            cmd = self.build(repo=typed, mirror_checkout=True, extra_mounts=[git])
        targets = ["/fluffle-tree/" + path.as_posix().lstrip("/") for path in (repo, git)]
        self.assertIn(f"FLUFFLE_CHECKOUT={targets[0]}", cmd)
        self.assertIn(f"type=bind,source={typed},target={targets[0]},readonly", cmd)
        self.assertIn(f"type=bind,source={git},target={targets[1]},readonly", cmd)

    def test_hardening_flags_are_present(self) -> None:
        cmd = self.build()
        for flag in ("--read-only", "--cap-drop", "no-new-privileges", "ALL"):
            self.assertIn(flag, cmd)
        self.assertIn("HOME=/auth-home", cmd)

    def test_repository_is_mounted_read_only_and_no_docker_socket(self) -> None:
        cmd = self.build()
        mounts = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--mount"]
        repo_mounts = [m for m in mounts if "target=/repo" in m]
        self.assertEqual(len(repo_mounts), 1)
        self.assertTrue(repo_mounts[0].endswith(",readonly"))
        self.assertFalse(any("docker.sock" in m for m in mounts))
        self.assertFalse(any("/var/run" in part for part in cmd))

    def test_each_profile_gets_only_its_own_credentials(self) -> None:
        cmd = self.build()
        auth = [m for m in cmd if "target=/auth-home" in m]
        self.assertEqual(len(auth), 1)
        self.assertIn(str(self.fx.state.auth_home("team-a")), auth[0])
        self.assertNotIn("team-b", " ".join(cmd))

    def test_review_arguments_follow_the_image_and_subcommand(self) -> None:
        cmd = self.build(review_args=["--base", "main"])
        image_at = cmd.index("img")
        self.assertEqual(cmd[image_at : image_at + 2], ["img", "review"])
        self.assertEqual(cmd[image_at + 2 :], ["--base", "main"])

    def test_commas_in_paths_are_refused(self) -> None:
        with self.assertRaises(docker.DockerError):
            docker.mount_args(Path("/tmp/a,b"), "/repo", readonly=True)

    def test_context_is_passed_to_docker(self) -> None:
        cmd = self.build(context="colima-x")
        self.assertEqual(cmd[:3], ["docker", "--context", "colima-x"])


class RunReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = Fixture(self)

    def call(self, **overrides) -> int:
        kwargs = dict(
            repo_arg=str(self.fx.repo),
            profile_override=None,
            wait=False,
            dry_run=False,
            max_files=150,
            review_args=[],
            docker_context=None,
            source_dir=self.fx.source,
            image="img",
        )
        kwargs.update(overrides)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return review.run_review(self.fx.config, self.fx.state, **kwargs)

    def test_dry_run_prints_the_command_and_creates_nothing(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = review.run_review(
                self.fx.config,
                self.fx.state,
                repo_arg=str(self.fx.repo),
                profile_override=None,
                wait=False,
                dry_run=True,
                max_files=150,
                review_args=["--", "--uncommitted"],
                docker_context=None,
                source_dir=self.fx.source,
                image="img",
            )
        self.assertEqual(rc, 0)
        self.assertIn("--uncommitted", out.getvalue())
        self.assertFalse(self.fx.state.root.exists())

    def test_repository_without_commits_still_runs_and_is_recorded_by_default(self) -> None:
        _remove_git_repo(self.fx.repo / ".git")
        _git_init(self.fx.repo, commit=False)
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=1) as run,
        ):
            rc = self.call()
        self.assertEqual(rc, 1)
        run.assert_called_once()
        (row,) = self.fx.state.read_runs()
        self.assertEqual(row["result"], "failure")

    def test_preflight_refuses_repository_without_commits_before_any_quota_use(self) -> None:
        _remove_git_repo(self.fx.repo / ".git")
        _git_init(self.fx.repo, commit=False)
        with mock.patch.object(docker, "build_image") as build, mock.patch.object(docker, "run_container") as run:
            with self.assertRaises(ConfigError):
                self.call(preflight=True)
        build.assert_not_called()
        run.assert_not_called()
        self.assertEqual(self.fx.state.read_runs(), [])

    def test_explicit_expected_head_survives_automatic_base_selection(self) -> None:
        scope = ["--uncommitted"]
        with mock.patch.object(docker, "review_command", wraps=docker.review_command) as dry_command:
            self.assertEqual(self.call(dry_run=True, review_args=scope, expected_head="saved-head"), 0)
        self.assertEqual(dry_command.call_args.kwargs["expected_head"], "saved-head")
        self.assertIn("--base-commit", dry_command.call_args.kwargs["review_args"])
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0) as run,
        ):
            self.assertEqual(self.call(review_args=scope, expected_head="saved-head"), 0)
        command = run.call_args.args[0]
        self.assertIn("FLUFFLE_PINNED_HEAD=saved-head", command)
        self.assertIn("--base-commit", command)
        received = self.fx.state.read_evidence(self.fx.state.read_runs()[-1]["request_id"])["review_input"]
        base = command[command.index("--base-commit") + 1]
        self.assertEqual(received, {"kind": "checkout", "head": "saved-head", "base": base})

    def test_full_local_target_still_starts_a_container(self) -> None:
        self.fx.state.ensure_profile("team-a")
        now = int(__import__("time").time())
        (self.fx.state.review_dir("team-a") / ".ledger").write_text(
            "".join(f"{now - 60 * i}\n" for i in range(3)), encoding="utf-8"
        )
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0) as run,
        ):
            rc = self.call()
        self.assertEqual(rc, 0)
        self.assertIn("FLUFFLE_ADVISORY_LIMIT=1", run.call_args.args[0])
        self.assertEqual(self.fx.state.read_runs()[0]["result"], "success")

    def test_successful_run_is_recorded_with_relative_report_path(self) -> None:
        def fake_run(cmd: list[str], log_path: object = None, on_abort: object = None) -> int:
            (self.fx.state.review_dir("team-a") / "FIXED.txt").write_text("report", encoding="utf-8", newline="\n")
            return 0

        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", side_effect=fake_run),
            mock.patch.object(review, "make_request_id", return_value="FIXED"),
        ):
            rc = self.call()
        self.assertEqual(rc, 0)
        (row,) = self.fx.state.read_runs()
        self.assertEqual(row["result"], "success")
        self.assertEqual(row["output_path"], "data/team-a/FIXED.txt")
        self.assertEqual(row["repository"], "projects/app")
        self.assertNotIn(str(self.fx.base), row["output_path"])

    def test_unconfirmed_abort_marks_recoverable_container_cleanup_pending(self) -> None:
        def abort(args: list[str], **kwargs: object) -> int:
            self.assertFalse(kwargs["on_abort"]())
            return docker.CANCELLED_BEFORE_START

        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", side_effect=abort),
            mock.patch.object(docker, "stop_container", return_value=False),
        ):
            with self.assertRaises(docker.CleanupPendingError):
                self.call(recoverable_container=True, request_id="recoverable-run")
        self.assertFalse((self.fx.state.running_dir() / "recoverable-run.json").exists())

    def test_unconfirmed_stop_warning_uses_the_pinned_context(self) -> None:
        target = docker.DockerTarget(Path("/private/docker-config"), "fluffle-run")
        warning = review._unconfirmed_stop_warning(target, "run-id")
        expected = review._stop_command_text(
            ["docker", "--config", str(target.config_dir), "--context", target.context, "stop", "fluffle-run-id"]
        )
        self.assertIn(f"Stop it with: {expected}", warning)
        self.assertRegex(warning, r"stop\W+fluffle-run-id")

    def test_powershell_escaping_doubles_ascii_and_curly_single_quotes(self) -> None:
        self.assertEqual(review._escape_powershell_quotes("C:\\work\\D’Arcy's"), "C:\\work\\D’’Arcy''s")
        self.assertEqual(review._escape_powershell_quotes("a‘b‚c‛d"), "a‘‘b‚‚c‛‛d")
        self.assertEqual(review._escape_powershell_quotes("plain path"), "plain path")

    def test_unconfirmed_stop_warning_uses_the_context_name_without_a_target(self) -> None:
        warning = review._unconfirmed_stop_warning("colima-x", "run-id")
        self.assertIn(
            f"Stop it with: {review._stop_command_text(['docker', '--context', 'colima-x', 'stop', 'fluffle-run-id'])}",
            warning,
        )

    def test_frozen_selection_mounts_saved_checkout_and_keeps_original_identity(self) -> None:
        frozen = self.fx.repo
        selection = review.Selection(repo=frozen, rel="original/checkout", profile="team-b")
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "review_command", wraps=docker.review_command) as command,
            mock.patch.object(docker, "run_container", return_value=0),
        ):
            rc = self.call(repo_arg="missing", request_id="saved-run", selection=selection)
        self.assertEqual(rc, 0)
        self.assertEqual(command.call_args.kwargs["repo"], frozen)
        self.assertEqual(command.call_args.kwargs["profile"], "team-b")
        (row,) = self.fx.state.read_runs()
        self.assertEqual(row["request_id"], "saved-run")
        self.assertEqual(row["repository"], "original/checkout")

    def test_frozen_git_checks_ignore_a_caller_checkout_override(self) -> None:
        frozen = self.fx.repo
        selection = review.Selection(repo=frozen, rel="original/checkout", profile="team-b")
        with (
            mock.patch.dict(os.environ, {"GIT_DIR": str(self.fx.base / "absent-git")}),
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0) as run,
        ):
            code = self.call(
                repo_arg="missing",
                request_id="saved-run",
                selection=selection,
                preflight=True,
                review_args=["--committed", "--base-commit", "HEAD"],
            )
        self.assertEqual(code, 0)
        run.assert_called_once()

    def test_failed_run_is_still_recorded(self) -> None:
        with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container", return_value=1):
            rc = self.call()
        self.assertEqual(rc, 1)
        (row,) = self.fx.state.read_runs()
        self.assertEqual(row["result"], "failure")
        self.assertEqual(row["output_path"], "")

    def test_scope_warning_for_large_diffs(self) -> None:
        err = io.StringIO()
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0),
            mock.patch.object(review, "changed_file_count", return_value=400),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(err),
        ):
            review.run_review(
                self.fx.config,
                self.fx.state,
                repo_arg=str(self.fx.repo),
                profile_override=None,
                wait=False,
                dry_run=False,
                max_files=150,
                review_args=[],
                docker_context=None,
                source_dir=self.fx.source,
                image="img",
            )
        self.assertIn("400 files", err.getvalue())


class BasePreflightTests(unittest.TestCase):
    """The base check refuses a scope CodeRabbit cannot diff before any container or slot."""

    uncommitted_scopes = (
        ["--uncommitted"],
        ["-t", "uncommitted"],
        ["-tuncommitted"],
        ["--type", "uncommitted"],
        ["--type=uncommitted"],
    )

    def setUp(self) -> None:
        self.fx = Fixture(self)
        # A test that returns a build ID leads to this question, which must not reach the real Docker.
        same = mock.patch.object(docker, "image_id", return_value="sha256:" + "a" * 64)
        same.start()
        self.addCleanup(same.stop)

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.fx.repo), *args], capture_output=True, text=True, check=True
        ).stdout.strip()

    def call(self, **overrides) -> int:
        kwargs = dict(
            repo_arg=str(self.fx.repo),
            profile_override=None,
            wait=False,
            dry_run=False,
            max_files=150,
            review_args=[],
            docker_context=None,
            source_dir=self.fx.source,
            image="img",
        )
        kwargs.update(overrides)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return review.run_review(self.fx.config, self.fx.state, **kwargs)

    def test_flag_value_reads_both_spellings_and_ignores_a_missing_value(self) -> None:
        self.assertEqual(review._flag_value(["--base", "main"], "--base"), "main")
        self.assertEqual(review._flag_value(["--base=main"], "--base"), "main")
        self.assertIsNone(review._flag_value(["--base"], "--base"))
        self.assertIsNone(review._flag_value([], "--base"))

    def test_uncommitted_without_a_fetched_remote_reviews_local_edits_against_head(self) -> None:
        head = self.git("rev-parse", "HEAD")
        before = self.git("status", "--porcelain")
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0) as run,
        ):
            for args in self.uncommitted_scopes:
                with self.subTest(args=args):
                    self.assertEqual(self.call(review_args=args), 0)
                    command = run.call_args.args[0]
                    expected = [*args, "--base-commit", head]
                    self.assertEqual(command[-len(expected) :], expected)
                    self.assertIn(f"FLUFFLE_PINNED_HEAD={head}", command)
        # The source repository is only read.
        self.assertEqual(self.git("status", "--porcelain"), before)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)

    def test_type_values_respect_option_boundaries_and_short_option_syntax(self) -> None:
        self.assertIsNone(review._review_type(["--dir", "-tuncommitted", "--", "--type=uncommitted"]))
        self.assertIsNone(review._review_type(["--dir", "--uncommitted", "-t"]))
        self.assertEqual(review._review_type(["-t=uncommitted"]), "=uncommitted")

    def test_last_type_controls_local_base_file_count_and_evidence(self) -> None:
        repo = self.fx.repo
        head = self.git("rev-parse", "HEAD")
        for args, expected in (
            (["--type", "uncommitted", "-tcommitted"], "committed"),
            (["-tcommitted", "--type", "uncommitted"], "uncommitted"),
            (["-tuncommitted", "--type=committed"], "committed"),
            (["--type=uncommitted", "--type", "all"], "all"),
            (["-t", "committed", "-tuncommitted"], "uncommitted"),
            (["-t", "uncommitted", "-t", "committed"], "committed"),
        ):
            with self.subTest(args=args):
                local = expected == "uncommitted"
                self.assertEqual(
                    review.pin_uncommitted_base(repo, args), [*args, "--base-commit", head] if local else args
                )
                self.assertEqual(review.base_problem(repo, args) is not None, local)
                self.assertEqual(review.changed_file_count(repo, args), 0 if local else None)
                self.assertEqual(review._review_scope(repo, args)[0], {"type": expected})

    def test_automatic_uncommitted_base_tracks_head_after_quota_wait(self) -> None:
        def move_head(*_args: object, **_kwargs: object) -> None:
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(self.fx.repo),
                    "-c",
                    "user.name=test",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "-q",
                    "--allow-empty",
                    "-m",
                    "advanced",
                ],
                check=True,
            )

        with (
            mock.patch.object(review, "_wait_for_slot", side_effect=move_head),
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0) as run,
        ):
            self.assertEqual(self.call(wait=True, review_args=["--uncommitted"]), 0)
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(run.call_args.args[0][-3:], ["--uncommitted", "--base-commit", head])

    def test_automatic_uncommitted_base_tracks_head_after_image_build(self) -> None:
        def move_head(*_args: object, **_kwargs: object) -> None:
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(self.fx.repo),
                    "-c",
                    "user.name=test",
                    "-c",
                    "user.email=test@example.invalid",
                    "commit",
                    "-q",
                    "--allow-empty",
                    "-m",
                    "advanced",
                ],
                check=True,
            )

        with (
            mock.patch.object(docker, "build_image", side_effect=move_head),
            mock.patch.object(docker, "run_container", return_value=0) as run,
        ):
            self.assertEqual(self.call(review_args=["--uncommitted"]), 0)
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(run.call_args.args[0][-3:], ["--uncommitted", "--base-commit", head])

    def test_a_linked_checkout_with_broken_metadata_is_refused_before_admission(self) -> None:
        with (
            mock.patch.object(review, "admit_metadata", return_value=review.MetadataAdmission(False, None)),
            mock.patch.object(docker, "build_image") as build,
            mock.patch.object(docker, "run_container") as run,
        ):
            with self.assertRaisesRegex(ConfigError, "does not link back"):
                self.call()
        build.assert_not_called()
        run.assert_not_called()

    def test_rejected_metadata_prevents_scope_inspection_even_for_dry_runs(self) -> None:
        for dry_run in (True, False):
            with (
                self.subTest(dry_run=dry_run),
                mock.patch.object(review, "admit_metadata", return_value=review.MetadataAdmission(False, None)),
                mock.patch.object(review, "_git") as inspect,
                mock.patch.object(docker, "review_command") as command,
            ):
                with self.assertRaisesRegex(ConfigError, "no quota was used"):
                    self.call(dry_run=dry_run, review_args=["--uncommitted"])
                inspect.assert_not_called()
                command.assert_not_called()

    def test_a_dir_without_a_folder_is_refused(self) -> None:
        for args in (["--dir"], ["--dir="], ["--uncommitted", "--dir", ""]):
            for dry_run in (True, False):
                with (
                    self.subTest(args, dry_run=dry_run),
                    self.assertRaisesRegex(ConfigError, "Pass a folder"),
                ):
                    self.call(dry_run=dry_run, review_args=args)

    def test_a_selected_folder_that_becomes_another_folder_is_refused(self) -> None:
        repo = self.fx.repo
        (repo / "target").mkdir()

        def moved(*_args: object, **_kw: object) -> None:
            (repo / "chosen").rmdir()
            if link:
                (repo / "chosen").symlink_to("target", target_is_directory=True)

        for selected, link in (("chosen", True), ("chosen/../target", False)):
            if link and os.name == "nt":
                continue  # a link needs a privilege there
            (repo / "chosen").mkdir()
            with (
                self.subTest(selected),
                mock.patch.object(docker, "build_image", side_effect=moved),
                mock.patch.object(docker, "run_container", return_value=0) as run,
            ):
                with self.assertRaisesRegex(ConfigError, "changed while this review was being prepared"):
                    self.call(review_args=["--dir", selected])
            run.assert_not_called()
            self.assertEqual(self.fx.state.read_runs(), [])
            if link:
                (repo / "chosen").unlink()
        with self.assertRaisesRegex(ConfigError, "'chosen/../target' does not exist"):
            self.call(review_args=["--dir", "chosen/../target"])

    def test_a_selected_folder_that_changes_while_git_runs_is_refused(self) -> None:
        """At the start and right before the launch, Git commands take time in which the folder can change."""
        repo = self.fx.repo
        (repo / "target").mkdir()
        (repo / "chosen").mkdir()
        (repo / "one.txt").write_text("a\n", encoding="utf-8")
        admits, starts, ends = review._git_exact, review._opens_same_repository, review.base_problem

        def change() -> None:
            if (repo / "chosen").is_dir() and not (repo / "chosen").is_symlink():
                (repo / "chosen").rmdir()
                if link:
                    (repo / "chosen").symlink_to("target", target_is_directory=True)

        def at_the_first_command(*args: object) -> str | None:
            answer = admits(*args)
            change()
            return answer

        def at_the_start(*args: Path) -> bool:
            same = starts(*args)
            change()
            return same

        def before_launch(*args: object) -> str | None:
            problem = ends(*args)
            if self.fx.state.running_info("moved"):
                change()
            return problem

        for name, moment, link in (
            ("_git_exact", at_the_first_command, True),
            ("_opens_same_repository", at_the_start, True),
            ("base_problem", before_launch, True),
            ("base_problem", before_launch, False),
        ):
            if link and os.name == "nt":
                continue  # a link needs a privilege there
            with (
                self.subTest(name, link=link),
                mock.patch.object(docker, "build_image", return_value="sha256:" + "a" * 64),
                mock.patch.object(docker, "run_container", return_value=0) as run,
                mock.patch.object(review, "changed_file_count", return_value=1),
                mock.patch.object(review, name, side_effect=moment),
            ):
                with self.assertRaisesRegex(ConfigError, "changed"):
                    self.call(review_args=["--dir", "chosen", "--base-commit", "HEAD"], request_id="moved")
            run.assert_not_called()
            self.assertEqual(self.fx.state.read_runs(), [])
            self.assertIsNone(self.fx.state.running_info("moved"))
            if link:
                (repo / "chosen").unlink()
            (repo / "chosen").mkdir()

    def test_a_folder_the_runner_cannot_reach_is_refused(self) -> None:
        """The runner sees the checkout at /repo, without its name, its parent or the host's absolute paths."""
        repo = self.fx.repo
        (repo / "part" / "deep").mkdir(parents=True)
        refused = [f"../{repo.name}", f"../{repo.name}/part", f"part/../../{repo.name}/part"]
        accepted = [".", "part", "part/..", "part/../part/deep", "/repo/part"]
        if os.name != "nt":  # a link needs a privilege there
            for name, target in {
                "absolute": repo / "part",
                "around": f"../{repo.name}/part",
                "through": "absolute/deep",
                "near": "part",
                "part/up": "../near/deep",
            }.items():
                (repo / name).symlink_to(target, target_is_directory=True)
            refused += ["absolute", "absolute/deep", "around", "through"]
            accepted += ["near", "near/deep", "part/up"]
        with mock.patch.object(docker, "build_image") as build, mock.patch.object(docker, "run_container") as launch:
            for folder in refused:
                for dry_run in (True, False):
                    with self.subTest(folder, dry_run=dry_run), self.assertRaisesRegex(ConfigError, "sees only the"):
                        self.call(dry_run=dry_run, review_args=["--dir", folder])
        build.assert_not_called()
        launch.assert_not_called()
        self.assertEqual(self.fx.state.read_runs(), [])
        for folder in accepted:
            with self.subTest(folder):
                self.assertEqual(self.call(dry_run=True, review_args=["--dir", folder]), 0)

    def test_a_windows_separator_or_drive_in_dir_is_refused(self) -> None:
        (self.fx.repo / "part" / "deep").mkdir(parents=True)
        with mock.patch.object(review, "_NOT_IN_FOLDER_NAMES", "\\:"):
            name = self.fx.repo.name
            for folder in ("part\\deep", f"..\\{name}\\part", f"C:../{name}", "C:part", "C:/part", "part/C:deep"):
                with self.subTest(folder), self.assertRaisesRegex(ConfigError, "with / between folder names"):
                    self.call(review_args=["--dir", folder])
            self.assertEqual(self.call(dry_run=True, review_args=["--dir", "part/deep"]), 0)

    @unittest.skipIf(os.name == "nt", "a link needs a privilege there")
    def test_a_link_that_becomes_a_loop_does_not_hang(self) -> None:
        (self.fx.repo / "loop").symlink_to("loop")
        self.assertFalse(review._stays_in_mount(self.fx.repo, ("loop",)))

    def test_an_option_after_dir_is_not_taken_for_a_folder(self) -> None:
        (self.fx.repo / "--agent").mkdir()
        with self.assertRaisesRegex(ConfigError, "Pass a folder after --dir"):
            self.call(dry_run=True, review_args=["--dir", "--agent"])
        self.assertEqual(self.call(dry_run=True, review_args=["--dir=--agent"]), 0)

    def test_a_folder_that_cannot_be_looked_up_is_a_wrong_dir(self) -> None:
        (self.fx.repo / "folder").mkdir()
        with mock.patch.object(Path, "is_dir", side_effect=OSError("File name too long")):
            selected, problem = review._review_directory(self.fx.repo, ["--dir", "folder"])
        self.assertIsNone(selected)
        self.assertIn("--dir must resolve to a directory", problem)

    def test_a_selected_folder_that_disappears_at_the_start_is_not_called_another_repository(self) -> None:
        folder = self.fx.repo / "folder"
        folder.mkdir()
        lookup = review._selected_checkout

        def select(*args: object) -> Path | None:
            folder.rmdir()
            return lookup(*args)

        with mock.patch.object(review, "_selected_checkout", side_effect=select):
            with self.assertRaisesRegex(ConfigError, "'folder' does not exist"):
                self.call(review_args=["--dir", "folder"])

    def test_a_selected_folder_that_disappears_during_the_build_is_refused(self) -> None:
        folder = self.fx.repo / "folder"
        folder.mkdir()
        with (
            mock.patch.object(docker, "build_image", side_effect=lambda *_args, **_kw: folder.rmdir()),
            mock.patch.object(docker, "run_container") as run,
        ):
            with self.assertRaisesRegex(ConfigError, "changed while this review was being prepared"):
                self.call(review_args=["--dir", "folder", "--base-commit", "HEAD"])
        run.assert_not_called()

    def test_file_count_follows_the_scope_coderabbit_reviews(self) -> None:
        repo = self.fx.repo
        self.git("checkout", "-q", "-b", "start")
        self.git("config", "user.name", "alice-example")
        self.git("config", "user.email", "alice@example.com")
        for name in ("one.txt", "two.txt"):
            (repo / name).write_text("a\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "files")
        (repo / "one.txt").write_text("b\n", encoding="utf-8")
        self.git("commit", "-qam", "change")
        (repo / "two.txt").write_text("b\n", encoding="utf-8")
        for name in ("new-0", "new-1", "   " if os.name != "nt" else "new-2"):
            (repo / name).write_text("", encoding="utf-8")
        base = ["--base", "start~1"]
        for args, expected in (
            (["--uncommitted"], 1),
            (["-t", "uncommitted"], 1),
            (["--uncommitted", "--include-untracked"], 4),
            ([*base, "--committed"], 1),
            ([*base, "--type=committed"], 1),
            (["--base-commit", "start~1", "--committed", "--base", "missing"], 1),
            (["--base-commit", "missing", "--base", "start"], None),
            (base, 2),
            ([*base, "--include-untracked"], 5),
            (["--base", "missing"], None),
            ([], None),
        ):
            with self.subTest(args):
                self.assertEqual(review.changed_file_count(repo, args), expected)
        real = review._git_names

        def failing(folder: Path, *args: str) -> list[bytes] | None:
            return None if args[0] == "ls-files" else real(folder, *args)

        with mock.patch.object(review, "_git_names", side_effect=failing):
            self.assertIsNone(review.changed_file_count(repo, [*base, "--include-untracked"]))

    def test_file_count_takes_a_file_deleted_from_git_but_still_there_once(self) -> None:
        (self.fx.repo / "one.txt").write_text("a\n", encoding="utf-8")
        self.git("add", "one.txt")
        self.git("-c", "user.name=alice-example", "-c", "user.email=alice@example.com", "commit", "-qm", "one")
        self.git("rm", "-q", "--cached", "one.txt")
        for args in (["--uncommitted"], ["--base", "HEAD"]):
            self.assertEqual(review.changed_file_count(self.fx.repo, [*args, "--include-untracked"]), 1)

    def test_file_count_is_not_confused_by_a_file_named_like_a_revision(self) -> None:
        identity = ("-c", "user.name=alice-example", "-c", "user.email=alice@example.com")
        for name in ("HEAD", "one.txt"):
            (self.fx.repo / name).write_text("a\n", encoding="utf-8")
            self.git("add", name)
            self.git(*identity, "commit", "-qm", name)
        for base in ("--base", "--base-commit"):
            for scope in (["--committed"], []):
                with self.subTest(base, scope=scope):
                    self.assertEqual(review.changed_file_count(self.fx.repo, [base, "HEAD~", *scope]), 1)

    def test_file_count_takes_a_renamed_file_once(self) -> None:
        repo = self.fx.repo
        identity = ("-c", "user.name=alice-example", "-c", "user.email=alice@example.com")
        (repo / "src").mkdir()
        for name in ("one", "two"):
            (repo / "src" / name).write_text(f"{name}\n" * 20, encoding="utf-8")
        self.git("add", ".")
        self.git(*identity, "commit", "-qm", "files")
        for name in ("one", "two"):
            self.git("mv", f"src/{name}", f"src/new-{name}")
        self.assertEqual(review.changed_file_count(repo, ["--uncommitted"]), 2)
        self.git(*identity, "commit", "-qm", "rename")
        self.git("config", "status.renames", "copies")
        for name in ("copy-1", "copy-2"):
            (repo / name).write_text("one\n" * 20, encoding="utf-8")
        (repo / "src/new-one").write_text("one\n" * 20 + "more\n", encoding="utf-8")
        self.git("add", ".")
        self.assertEqual(review.changed_file_count(repo, ["--uncommitted"]), 3)
        self.git("reset", "-q", "--hard")
        for args in (["--base", "HEAD~1"], ["--base", "HEAD~1", "--committed"]):
            self.assertEqual(review.changed_file_count(repo, args), 2)
            if (repo / "SRC").is_dir():  # a disk that ignores letter case
                self.assertEqual(review.changed_file_count(repo, [*args, "--dir", "SRC"]), 2)

    def test_a_stop_during_the_last_checks_prevents_the_launch(self) -> None:
        def count(*_args: object) -> int:
            if counted.call_count == 2:
                self.fx.state.request_cancel("stopped")
            return 1

        with (
            mock.patch.object(docker, "build_image", return_value="sha256:" + "a" * 64),
            mock.patch.object(docker, "image_id", return_value="sha256:" + "a" * 64),
            mock.patch.object(docker, "run_container") as run,
            mock.patch.object(review, "changed_file_count", side_effect=count) as counted,
        ):
            self.assertEqual(self.call(request_id="stopped"), review.EXIT_INTERRUPTED)
        run.assert_not_called()
        self.assertEqual(self.fx.state.read_runs()[-1]["result"], "interrupted")

    def test_file_count_reads_the_submodule_that_dir_selects(self) -> None:
        part = self.fx.repo / "part"
        _git_init(part, commit=True)
        (part / "src").mkdir()
        for name in ("one", "src/two"):
            (part / name).write_text("", encoding="utf-8")
        head = review._git(part, "rev-parse", "HEAD")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{head},part")
        for folder, expected in (("part", 2), ("part/src", 1)):
            args = ["--uncommitted", "--include-untracked", "--dir", folder]
            self.assertEqual(review.changed_file_count(self.fx.repo, args, part), expected)

    def test_a_submodules_git_directory_is_not_one_of_its_folders(self) -> None:
        part = self.fx.repo / "part"
        _git_init(part, commit=True)
        store = self.fx.repo / ".git" / "modules" / "part"
        store.parent.mkdir()
        (part / ".git").rename(store)
        (part / ".git").write_text("gitdir: ../.git/modules/part\n", encoding="utf-8")
        self.git("config", "--file", str(store / "config"), "core.worktree", "../../../part")
        head = review._git(part, "rev-parse", "HEAD")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{head},part")
        self.assertEqual(self.call(dry_run=True, review_args=["--uncommitted", "--dir", "part"]), 0)
        for folder in (".git/modules/part", ".git/modules/part/refs"):
            with self.subTest(folder), self.assertRaisesRegex(ConfigError, "in another Git repository"):
                self.call(dry_run=True, review_args=["--uncommitted", "--dir", folder])
        self.assertIsNone(review.changed_file_count(self.fx.repo, ["--uncommitted", "--dir", "."], part))

    def test_a_selected_folder_that_disappears_last_is_refused_without_checks_or_estimates(self) -> None:
        folder = self.fx.repo / "folder"
        folder.mkdir()
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container") as run,
            mock.patch.object(self.fx.state, "mark_running", side_effect=lambda *_args: folder.rmdir()),
        ):
            with self.assertRaisesRegex(ConfigError, "changed before launch"):
                self.call(review_args=["--dir", "folder"])
        run.assert_not_called()

    def test_a_selected_folder_that_disappears_between_the_last_two_lookups_is_refused(self) -> None:
        folder = self.fx.repo / "folder"
        folder.mkdir()
        lookup = review._selected_checkout

        def select(*args: object) -> Path | None:
            if marked.called and folder.exists():
                folder.rmdir()  # the check just before this one still found the folder
            return lookup(*args)

        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0) as run,
            mock.patch.object(self.fx.state, "mark_running") as marked,
            mock.patch.object(review, "_selected_checkout", side_effect=select),
        ):
            with self.assertRaisesRegex(ConfigError, "changed before launch"):
                self.call(review_args=["--dir", "folder"])
        self.assertFalse(folder.exists())
        run.assert_not_called()

    def test_a_selected_folder_that_disappears_during_the_last_count_is_refused(self) -> None:
        folder = self.fx.repo / "folder"
        folder.mkdir()

        def count(*_args: object) -> int:
            if counted.call_count == 2:
                folder.rmdir()
            return 1

        with (
            mock.patch.object(docker, "build_image", return_value="sha256:" + "a" * 64),
            mock.patch.object(docker, "run_container") as run,
            mock.patch.object(review, "changed_file_count", side_effect=count) as counted,
        ):
            with self.assertRaisesRegex(ConfigError, "changed before launch"):
                self.call(review_args=["--dir", "folder", "--base-commit", "HEAD"])
        run.assert_not_called()

    def test_a_checkout_that_disappears_before_the_last_count_is_refused_and_not_a_failed_review(self) -> None:
        repo = self.fx.repo
        (repo / "one.txt").write_text("a\n", encoding="utf-8")
        self.git("add", "one.txt")
        self.assertEqual(review.changed_file_count(repo, ["--uncommitted"]), 1)
        with (
            mock.patch.object(docker, "build_image", return_value="sha256:" + "a" * 64),
            mock.patch.object(docker, "run_container") as run,
            mock.patch.object(
                self.fx.state, "mark_running", side_effect=lambda *_args: repo.rename(repo.with_name("gone"))
            ),
        ):
            with self.assertRaisesRegex(ConfigError, "changed before launch"):
                self.call(review_args=["--uncommitted"])
        run.assert_not_called()
        self.assertEqual(self.fx.state.read_runs(), [])
        self.assertIsNone(review.changed_file_count(repo, ["--uncommitted"]))

    def test_a_folder_replaced_during_the_last_count_is_refused_and_leaves_nothing_running(self) -> None:
        folder, gone = self.fx.repo / "folder", self.fx.repo / "gone"
        folder.mkdir()
        (folder / "one.txt").write_text("a\n", encoding="utf-8")
        self.git("add", ".")
        real = review.spelled_on_disk
        # A link in its place leads outside the checkout or to itself, or its name no longer resolves.
        for error in (ValueError, RuntimeError, OSError):

            def spelled(*args: Path, error: type[Exception] = error) -> Path:
                if not self.fx.state.running_info("swapped"):
                    return real(*args)
                folder.rename(gone)
                raise error("replaced")

            with (
                self.subTest(error),
                mock.patch.object(docker, "build_image", return_value="sha256:" + "a" * 64),
                mock.patch.object(docker, "run_container") as run,
                mock.patch.object(review, "spelled_on_disk", side_effect=spelled),
            ):
                with self.assertRaisesRegex(ConfigError, "changed before launch"):
                    self.call(review_args=["--uncommitted", "--dir", "folder"], request_id="swapped")
            run.assert_not_called()
            self.assertEqual(self.fx.state.read_runs(), [])
            self.assertIsNone(self.fx.state.running_info("swapped"))
            gone.rename(folder)

    def test_metadata_that_changes_during_a_wait_is_refused_before_git_counts_again(self) -> None:
        pointer = self.fx.repo / ".git" / "commondir"
        with (
            mock.patch.object(docker, "build_image", return_value="sha256:" + "a" * 64),
            mock.patch.object(docker, "run_container") as run,
            mock.patch.object(
                self.fx.state, "mark_running", side_effect=lambda *_args: pointer.write_text("/elsewhere\n")
            ),
            mock.patch.object(review, "changed_file_count", return_value=1) as counted,
        ):
            with self.assertRaisesRegex(ConfigError, "changed before launch"):
                self.call(review_args=["--uncommitted"])
        run.assert_not_called()
        counted.assert_called_once()

    def test_a_base_deleted_during_the_last_count_is_refused_without_checks(self) -> None:
        self.git("branch", "short-lived")

        def count(*_args: object) -> int:
            if counted.call_count == 2:
                self.git("branch", "-D", "short-lived")
            return 1

        with (
            mock.patch.object(docker, "build_image", return_value="sha256:" + "a" * 64),
            mock.patch.object(docker, "image_id", return_value="sha256:" + "a" * 64),
            mock.patch.object(docker, "run_container", return_value=0) as run,
            mock.patch.object(review, "changed_file_count", side_effect=count) as counted,
        ):
            with self.assertRaisesRegex(ConfigError, "changed before launch"):
                self.call(review_args=["--base", "short-lived"])
        run.assert_not_called()

    def test_a_second_dir_is_refused_before_any_container(self) -> None:
        for second in (["--dir", "nested"], ["--dir=nested"]):
            for dry_run in (True, False):
                with self.subTest(second, dry_run=dry_run), mock.patch.object(docker, "build_image") as build:
                    with self.assertRaisesRegex(ConfigError, "Pass --dir only once"):
                        self.call(dry_run=dry_run, review_args=["--dir", ".", *second])
                    build.assert_not_called()

    def test_a_repository_that_appears_in_the_selected_folder_is_refused_before_launch(self) -> None:
        folder = self.fx.repo / "folder"
        folder.mkdir()
        with (
            mock.patch.object(docker, "build_image", side_effect=lambda *_args, **_kw: _git_init(folder, commit=True)),
            mock.patch.object(docker, "run_container") as run,
        ):
            with self.assertRaisesRegex(ConfigError, "changed while this review was being prepared"):
                self.call(review_args=["--dir", "folder"])
        run.assert_not_called()

    def test_preflight_looks_for_commits_in_the_submodule_that_dir_selects(self) -> None:
        for committed in (True, False):
            with self.subTest(committed=committed):
                outer = self.fx.code / "projects" / f"outer-{committed}"
                outer.mkdir(parents=True)
                _git_init(outer, commit=False)
                _git_init(outer / "part", commit=committed)
                entry = f"160000,{'a' * 40},part"
                subprocess.run(["git", "-C", str(outer), "update-index", "--add", "--cacheinfo", entry], check=True)
                options = {
                    "repo_arg": str(outer),
                    "profile_override": self.fx.config.repos["projects/app"].profile,
                    "preflight": True,
                    "dry_run": True,
                    "review_args": ["--dir", "part"],
                }
                if committed:
                    self.assertEqual(self.call(**options), 0)
                else:
                    with self.assertRaisesRegex(ConfigError, "has no commits"):
                        self.call(**options)

    def test_dir_in_another_repository_is_refused_before_its_history_is_read(self) -> None:
        nested = self.fx.repo / "nested"
        nested.mkdir()
        (nested / ".git").write_text("gitdir: /elsewhere/private.git\n", encoding="utf-8")
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run), mock.patch.object(review, "_git") as inspect:
                with self.assertRaisesRegex(ConfigError, "--dir nested is in another Git repository"):
                    self.call(dry_run=dry_run, review_args=["--uncommitted", "--dir", "nested"])
                inspect.assert_not_called()

    def test_metadata_is_checked_again_after_each_wait_before_git_reads_the_checkout(self) -> None:
        good, bad = review.MetadataAdmission(True, None), review.MetadataAdmission(False, None)
        for waits, answers in ((False, [good, bad]), (True, [good, good, bad])):
            events: list[str] = []
            pending = iter(answers)

            def admit(*_args: object, events: list[str] = events, pending: Iterator = pending) -> object:
                events.append("admit")
                return next(pending)

            def read(*_args: object, events: list[str] = events, **_kwargs: object) -> str:
                events.append("git")
                return "main"

            def pause(*_args: object, events: list[str] = events, **_kwargs: object) -> None:
                events.append("wait")

            with (
                self.subTest(waits=waits),
                mock.patch.object(review, "admit_metadata", side_effect=admit),
                mock.patch.object(review, "_git", side_effect=read),
                mock.patch.object(docker, "build_image", side_effect=pause),
                mock.patch.object(review, "_wait_for_slot", side_effect=pause),
                mock.patch.object(docker, "run_container") as run,
            ):
                with self.assertRaisesRegex(ConfigError, "changed while this review was being prepared"):
                    self.call(wait=waits, review_args=["--uncommitted"])
            run.assert_not_called()
            self.assertEqual(events[-2:], ["wait", "admit"])
            self.assertEqual(events.count("wait"), 1 + waits)

    def test_a_checkout_that_becomes_broken_before_launch_is_refused(self) -> None:
        good, bad = review.MetadataAdmission(True, None), review.MetadataAdmission(False, None)
        for answers in ([good, bad], [good, good, bad]):  # after the image build, and just before launch
            with (
                self.subTest(checks=len(answers)),
                mock.patch.object(review, "admit_metadata", side_effect=answers) as admit,
                mock.patch.object(docker, "build_image"),
                mock.patch.object(docker, "run_container") as run,
            ):
                with self.assertRaisesRegex(ConfigError, "no longer usable"):
                    self.call()
            run.assert_not_called()
            self.assertEqual(admit.call_count, len(answers))

    def test_a_checkout_whose_git_directory_is_deleted_before_launch_is_refused(self) -> None:
        def delete_git_directory(*_args: object, **_kwargs: object) -> None:
            _remove_git_repo(self.fx.repo / ".git")

        with (
            mock.patch.object(docker, "build_image", side_effect=delete_git_directory),
            mock.patch.object(docker, "run_container") as run,
        ):
            with self.assertRaisesRegex(ConfigError, "no longer usable"):
                self.call()
        run.assert_not_called()

    def test_another_valid_git_directory_that_replaces_the_real_one_is_refused(self) -> None:
        def swap_git_directory(*_args: object, **_kwargs: object) -> None:
            shutil.copytree(self.fx.repo / ".git", self.fx.code / "twin.git")
            (self.fx.repo / ".git").rename(self.fx.code / "first.git")
            (self.fx.code / "twin.git").rename(self.fx.repo / ".git")  # same path, same HEAD, another folder

        with (
            mock.patch.object(docker, "build_image", side_effect=swap_git_directory),
            mock.patch.object(docker, "run_container") as run,
        ):
            with self.assertRaisesRegex(ConfigError, "changed while this review was being prepared"):
                self.call()
        run.assert_not_called()

    def test_an_empty_git_directory_that_replaces_the_real_one_is_refused(self) -> None:
        def replace_git_directory(*_args: object, **_kwargs: object) -> None:
            _remove_git_repo(self.fx.repo / ".git")
            (self.fx.repo / ".git").mkdir()

        with (
            mock.patch.object(docker, "build_image", side_effect=replace_git_directory),
            mock.patch.object(docker, "run_container") as run,
        ):
            with self.assertRaisesRegex(ConfigError, "no longer usable"):
                self.call()
        run.assert_not_called()

    def test_a_stop_accepted_before_a_late_metadata_refusal_is_reported_as_interrupted(self) -> None:
        with (
            mock.patch.object(
                review,
                "admit_metadata",
                side_effect=[review.MetadataAdmission(True, None), review.MetadataAdmission(False, None)],
            ),
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container") as run,
            mock.patch.object(self.fx.state, "cancel_requested", return_value=True),
        ):
            self.assertEqual(self.call(), review.EXIT_INTERRUPTED)
        run.assert_not_called()

    def test_a_metadata_mount_that_changes_before_launch_is_refused(self) -> None:
        changed = [self.fx.code / "shared-metadata"]
        with (
            mock.patch.object(
                review,
                "admit_metadata",
                side_effect=[review.MetadataAdmission(True, None), review.MetadataAdmission(True, changed[0])],
            ),
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container") as run,
        ):
            with self.assertRaisesRegex(ConfigError, "changed while this review was being prepared"):
                self.call()
        run.assert_not_called()

    def test_automatic_uncommitted_base_is_rechecked_after_image_build(self) -> None:
        def remove_head(*_args: object, **_kwargs: object) -> None:
            self.git("update-ref", "-d", "HEAD")

        with (
            mock.patch.object(docker, "build_image", side_effect=remove_head),
            mock.patch.object(docker, "run_container") as run,
        ):
            with self.assertRaisesRegex(ConfigError, "No review was started"):
                self.call(review_args=["--uncommitted"])
        run.assert_not_called()

    def test_a_remote_less_repository_without_commits_still_has_no_base(self) -> None:
        empty = self.fx.code / "projects" / "empty"
        empty.mkdir()
        _git_init(empty, commit=False)
        for args in self.uncommitted_scopes:
            with self.subTest(args=args):
                self.assertEqual(review.pin_uncommitted_base(empty, args), args)
                self.assertIn("no fetched remote", review.base_problem(empty, args) or "")

    def test_pinning_skips_explicit_bases_and_unusable_scopes(self) -> None:
        repo = self.fx.repo
        for args in (["--uncommitted", "--base", "main"], ["--uncommitted", "--base-commit=abc"], ["--base", "x"]):
            self.assertEqual(review.pin_uncommitted_base(repo, args), args)
        self.assertEqual(
            review.pin_uncommitted_base(repo, ["--uncommitted", "--dir", "missing"]),
            ["--uncommitted", "--dir", "missing"],
        )
        with mock.patch.object(review, "_git", return_value=None):
            self.assertEqual(review.pin_uncommitted_base(repo, ["--uncommitted"]), ["--uncommitted"])

    def test_uncommitted_with_a_fetched_remote_base_runs(self) -> None:
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container", return_value=0):
            self.assertEqual(self.call(review_args=["--uncommitted"]), 0)

    def test_an_explicit_local_base_runs_and_an_unknown_base_is_refused(self) -> None:
        self.git("branch", "release", "HEAD")
        with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container", return_value=0):
            self.assertEqual(self.call(review_args=["--base", "release"]), 0)
        with mock.patch.object(docker, "build_image") as build:
            with self.assertRaisesRegex(ConfigError, "neither a local branch"):
                self.call(review_args=["--base", "missing"])
        build.assert_not_called()

    def test_an_origin_base_resolves_when_no_local_branch_exists(self) -> None:
        self.git("update-ref", "refs/remotes/origin/next", "HEAD")
        with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container", return_value=0):
            self.assertEqual(self.call(review_args=["--base=next"]), 0)

    def test_a_base_commit_must_exist_in_the_clone(self) -> None:
        head = self.git("rev-parse", "HEAD")
        with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container", return_value=0):
            self.assertEqual(self.call(review_args=["--base-commit", head]), 0)
        with mock.patch.object(docker, "build_image") as build:
            with self.assertRaisesRegex(ConfigError, "is not in this repository"):
                self.call(review_args=["--base-commit=0000000000000000000000000000000000000000"])
        build.assert_not_called()

    def test_a_plain_scope_skips_the_base_check(self) -> None:
        with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container", return_value=0):
            self.assertEqual(self.call(review_args=["--base"]), 0)


if __name__ == "__main__":
    unittest.main()

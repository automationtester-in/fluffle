"""Every command through main(), with Docker, GitHub and the network replaced by fakes."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import runpy
import shlex
import shutil
import sys
import tempfile
import time
import types
import unittest
from concurrent.futures import Future
from pathlib import Path, PureWindowsPath
from threading import Event
from unittest import mock
from urllib.parse import urlsplit
from urllib.request import url2pathname

from fluffle import cli, dashboard, docker, onboard, policy, review
from fluffle.config import ConfigError, _shell_quote, settings_command, spelled_on_disk
from fluffle.request_store import RequestStore
from fluffle.state import DASHBOARD_REQUEST_ID_ENV, State, utc_iso
from tests.support import Workspace, toml_path, toml_settings
from tests.test_request_store import git

NO_DOCKER = {
    "build_image": mock.patch.object(docker, "build_image", return_value=None),
    "check_daemon": mock.patch.object(docker, "check_daemon", return_value=(True, "29.0")),
}


class Captured:
    def __init__(self) -> None:
        self.out = io.StringIO()
        self.err = io.StringIO()

    @property
    def text(self) -> str:
        return self.out.getvalue()

    @property
    def errtext(self) -> str:
        return self.err.getvalue()


def run(argv: list[str]) -> tuple[int, Captured]:
    cap = Captured()
    with contextlib.redirect_stdout(cap.out), contextlib.redirect_stderr(cap.err):
        rc = cli.main(argv)
    return rc, cap


class RepositoryDefaultsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.rel = "projects/app"
        self.defaults = {"scope": "committed", "base": "main", "profiles": ["team-b", "team-a"]}

    def test_defaults_are_checked_before_any_review(self) -> None:
        from fluffle.config import build_config, load_document

        doc = load_document(self.ws.conf.read_text(encoding="utf-8"))
        for invalid in (
            [],
            {"./projects/app": self.defaults},
            {"not-mapped": self.defaults},
            {"/projects/app": self.defaults},
            {self.rel: "main"},
            {self.rel: {}},
            {self.rel: {"typo": True}},
            {self.rel: {"scope": "all"}},
            {self.rel: {"scope": "uncommitted", "base": "main"}},
            {self.rel: {"base": "--agent"}},
            {self.rel: {"base": "two words"}},
            {self.rel: {"base": 5}},
            {self.rel: {"profiles": "team-a"}},
            {self.rel: {"profiles": []}},
            {self.rel: {"profiles": ["unknown"]}},
            {self.rel: {"profiles": ["team-a", "team-a"]}},
        ):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ConfigError, "defaults"):
                build_config({**doc, "defaults": invalid}, self.ws.conf)

    def test_defaults_name_the_path_spelling_to_use(self) -> None:
        for spelling in ("./projects/app", "projects/app/", "projects\\app"):
            with self.subTest(spelling=spelling):
                with self.assertRaisesRegex(ConfigError, "write the path as 'projects/app'"):
                    self.ws.change_settings(defaults={spelling: self.defaults})

    def test_settings_edits_keep_defaults_and_unmapping_removes_only_its_own(self) -> None:
        other = "projects/app.two"
        self.ws.append_settings(f"repo {other} team-b\n")
        self.ws.change_settings(defaults={self.rel: self.defaults, other: {"scope": "uncommitted"}})
        self.assertEqual(run(self.ws.argv("profile", "set-limit", "team-a", "4"))[0], 0)
        saved = self.ws.config().repos[self.rel]
        self.assertEqual((saved.scope, saved.base, saved.request_profiles), ("committed", "main", ("team-b", "team-a")))
        before = self.ws.conf.read_bytes()
        self.assertEqual(run(self.ws.argv("unmap", self.rel))[0], 0)
        self.assertTrue(any(p.read_bytes() == before for p in (self.ws.base / "backups").glob("*.toml")))
        self.assertNotIn(self.rel, self.ws.config().repos)
        self.assertEqual(self.ws.config().repos[other].scope, "uncommitted")

    def test_request_defaults_and_explicit_replacements(self) -> None:
        self.ws.change_settings(defaults={self.rel: self.defaults})
        with (
            mock.patch.object(docker, "active_context", return_value="ctx"),
            mock.patch.object(cli.grouped, "GroupedReviews") as factory,
        ):
            manager = factory.return_value
            manager.create.return_value = ({"id": "req-example"}, [])
            manager.execute.return_value = 0
            for flags, profiles, base, local in (
                ([], ["team-b", "team-a"], "main", False),
                (["--profile", "team-a"], ["team-a"], "main", False),
                (["--uncommitted"], ["team-b", "team-a"], None, True),
                (["--base", "trunk"], ["team-b", "team-a"], "trunk", False),
            ):
                rc, output = run(self.ws.argv("request", "start", self.rel, *flags))
                self.assertEqual(rc, 0, output.errtext)
                self.assertEqual(manager.create.call_args.args[1], profiles)
                self.assertEqual(manager.create.call_args.kwargs, dict(base=base, local=local, include_untracked=False))
            self.ws.change_settings(defaults={self.rel: {"scope": "uncommitted", "profiles": ["team-a"]}})
            self.assertEqual(run(self.ws.argv("request", "start", self.rel))[0], 0)
            self.assertTrue(manager.create.call_args.kwargs["local"])
            self.assertEqual(run(self.ws.argv("request", "start", self.rel, "--base", "trunk"))[0], 0)
            self.assertFalse(manager.create.call_args.kwargs["local"])
            other = self.ws.add_repo("projects/other")
            rc, output = run(self.ws.argv("request", "start", str(other), "--profile", "team-a", "--base", "trunk"))
            self.assertEqual(rc, 0, output.errtext)
            manager.create.assert_called_with(
                str(other), ["team-a"], base="trunk", local=False, include_untracked=False
            )

    def test_missing_request_profiles_never_fall_back_to_the_standalone_mapping(self) -> None:
        with mock.patch.object(docker, "active_context") as active:
            rc, output = run(self.ws.argv("request", "start", self.rel, "--uncommitted"))
        self.assertEqual(rc, 2)
        self.assertIn("--profile", output.errtext)
        active.assert_not_called()

    def test_live_defaults_respect_profile_overrides_and_explicit_scope(self) -> None:
        self.ws.change_settings(defaults={self.rel: self.defaults})
        with mock.patch.object(docker, "review_command", wraps=docker.review_command) as command:
            for flags, expected in (
                (["--agent"], ["--committed", "--base", "main", "--agent"]),
                (["--base=trunk"], ["--base=trunk"]),
                (["--uncommitted"], ["--uncommitted"]),
                (["--type", "all"], ["--type", "all"]),
                (["-tuncommitted"], ["-tuncommitted"]),
                (["--base-commit", "HEAD"], ["--base-commit", "HEAD"]),
                (["findings", "--agent"], ["findings", "--agent"]),
                (["--usage"], ["--usage"]),
            ):
                rc, output = run(self.ws.argv("review", self.rel, "--dry-run", "--profile", "team-b", *flags))
                self.assertEqual(rc, 0, output.errtext)
                self.assertEqual(command.call_args.kwargs["review_args"], expected)
                self.assertEqual(command.call_args.kwargs["profile"], "team-b")
            with mock.patch.dict(os.environ, {DASHBOARD_REQUEST_ID_ENV: "run-example"}):
                self.assertEqual(run(self.ws.argv("review", self.rel, "--dry-run"))[0], 0)
                self.assertEqual(command.call_args.kwargs["review_args"], [])
            self.ws.change_settings(defaults={self.rel: {"scope": "uncommitted"}})
            self.assertEqual(run(self.ws.argv("review", self.rel, "--dry-run"))[0], 0)
            self.assertEqual(command.call_args.kwargs["review_args"], ["--uncommitted"])


class RequestParsingTests(unittest.TestCase):
    def test_grouped_request_start_flags_parse(self) -> None:
        args = cli.parse_argv(
            [
                "request",
                "start",
                "projects/app",
                "--base",
                "main",
                "--profile",
                "team-a",
                "--profile",
                "team-b",
                "--uncommitted",
                "--include-untracked",
                "--wait",
            ]
        )
        self.assertEqual(args.request_action, "start")
        self.assertEqual(args.profile, ["team-a", "team-b"])
        self.assertTrue(args.include_untracked)
        self.assertTrue(args.wait)

    def test_grouped_request_action_arguments_parse(self) -> None:
        self.assertEqual(cli.parse_argv(["request", "show", "req-1"]).request_id, "req-1")
        self.assertEqual(cli.parse_argv(["request", "add", "req-1", "--profile", "team-a"]).profile, "team-a")
        retry = cli.parse_argv(["request", "retry", "req-1", "run-1"])
        self.assertEqual((retry.request_id, retry.run_id), ("req-1", "run-1"))
        stop = cli.parse_argv(["request", "stop", "req-1"])
        self.assertIsNone(stop.run_id)
        self.assertEqual(cli.parse_argv(["request", "list"]).request_action, "list")


class RequestCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(cli.docker, "active_context", side_effect=lambda context: context or "active-ctx")
        self.active_context = patcher.start()
        self.addCleanup(patcher.stop)

    def test_detached_worker_requires_launch_permit_when_requested(self) -> None:
        ws = Workspace(self)
        argv = ws.argv("request", "_execute", "req-saved", "run-attempt", "--await-launch")
        with mock.patch.object(cli.sys.stdin, "read", return_value=""):
            rc, output = run(argv)
            self.assertEqual(rc, 2)
            self.assertIn("closed before handing off", output.errtext)
        with (
            mock.patch.object(cli.sys.stdin, "read", return_value="1"),
            mock.patch.object(cli.grouped, "GroupedReviews") as factory,
        ):
            factory.return_value.store.runs.return_value = [{"id": "run-attempt"}]
            factory.return_value.execute.return_value = 0
            self.assertEqual(run(argv)[0], 0)

    def test_detached_worker_persists_a_configuration_error(self) -> None:
        ws = Workspace(self)
        ws.conf.unlink()
        with mock.patch.object(cli, "RequestStore") as store:
            store.return_value.runs.return_value = [
                {"id": "run-pending", "status": "pending"},
                {"id": "run-complete", "status": "complete"},
                {"id": "run-unrelated", "status": "pending"},
            ]
            argv = ws.argv("request", "_execute", "req-saved", "run-pending", "run-complete")
            self.assertEqual(run(argv)[0], 2)
            store.return_value.update_run.assert_called_once()
            self.assertEqual(store.return_value.update_run.call_args.args, ("req-saved", "run-pending"))
            self.assertEqual(store.return_value.update_run.call_args.kwargs["status"], "failure")
            self.assertIn("no settings yet", store.return_value.update_run.call_args.kwargs["reason"])

    def test_detached_worker_without_state_directory_prints_configuration_error(self) -> None:
        ws = Workspace(self)
        ws.conf.unlink()
        argv = ["--config", str(ws.conf), "request", "_execute", "req-saved", "run-pending"]
        with mock.patch.object(cli, "RequestStore") as store:
            self.assertEqual(run(argv)[0], 2)
            self.assertEqual(run(ws.argv("request", "show", "req-saved"))[0], 2)
            store.assert_not_called()

    def test_request_refuses_an_unidentified_docker_daemon(self) -> None:
        ws = Workspace(self)
        self.active_context.side_effect = lambda context: None
        with (
            mock.patch.dict(cli.os.environ) as env,
            mock.patch.object(cli.grouped, "GroupedReviews") as factory,
        ):
            env.pop("DOCKER_HOST", None)
            self.assertEqual(
                run(ws.argv("request", "start", "projects/app", "--base", "HEAD", "--profile", "team-a"))[0],
                2,
            )
        factory.assert_not_called()

    def test_request_list_and_show_do_not_resolve_docker(self) -> None:
        ws = Workspace(self)
        request = {"id": "req-saved"}
        with (
            mock.patch.object(cli.docker, "active_context", side_effect=AssertionError("Docker must not be probed")),
            mock.patch.object(cli.grouped, "GroupedReviews") as factory,
        ):
            factory.return_value.store.list.return_value = [request]
            factory.return_value.store.read.return_value = request
            factory.return_value.store.hosted.return_value = None
            factory.return_value.store.runs.return_value = []
            self.assertEqual(run(ws.argv("request", "list", "--json"))[0], 0)
            self.assertEqual(run(ws.argv("request", "show", "req-saved", "--json"))[0], 0)

    def test_show_local_provider_without_contacting_docker(self):
        ws = Workspace(self)
        with mock.patch.object(cli.grouped, "GroupedReviews") as factory:
            store = factory.return_value.store
            store.hosted.return_value = None
            store.read.return_value = {
                "id": "req-saved",
                "repository": "projects/app",
                "local": False,
                "base": "base",
                "head": "head",
                "created_at_utc": "2026-01-01T00:00:00Z",
            }
            store.runs.return_value = [
                {"id": "run-1", "provider": "pr-agent", "profile": "local", "status": "complete"}
            ]
            code, output = run(ws.argv("request", "show", "req-saved"))
            self.assertEqual(code, 0)
            self.assertIn("PR-Agent", output.text)

    def test_request_list_skips_a_damaged_record_and_warns_on_stderr(self) -> None:
        ws = Workspace(self)
        repo = ws.root / "projects/app"
        shutil.rmtree(repo / ".git")
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.email", "alice@example.com")
        git(repo, "config", "user.name", "alice-example")
        (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "base")
        store = RequestStore(ws.state)
        valid = store.create(repo, "projects/app", base="HEAD")
        damaged = store.create(repo, "projects/bad", base="HEAD")
        (store.records / damaged["id"] / "request.json").write_text('{"id":', encoding="utf-8")

        rc, output = run(ws.argv("request", "list", "--json"))

        self.assertEqual(rc, 0, output.errtext)
        self.assertEqual([row["id"] for row in json.loads(output.text)], [valid["id"]])
        self.assertIn(damaged["id"], output.errtext)
        self.assertIn("warning:", output.errtext)

    def test_request_start_uses_saved_head_for_local_edits(self) -> None:
        ws = Workspace(self)
        repo = ws.root / "projects/app"
        git(repo, "init", "--template=")
        git(repo, "config", "user.email", "alice@example.com")
        git(repo, "config", "user.name", "alice-example")
        git(repo, "config", "core.hooksPath", str(ws.base / "disabled-hooks"))
        tracked = repo / "tracked.txt"
        tracked.write_bytes(b"before\n")
        git(repo, "add", "tracked.txt")
        git(repo, "commit", "-qm", "base")
        tracked.write_bytes(b"after\n")
        head = git(repo, "rev-parse", "HEAD")
        argv = ws.argv("request", "start", ".", "--profile", "team-a")
        with (
            mock.patch.object(cli.Path, "cwd", return_value=repo),
            mock.patch.object(cli.grouped.GroupedReviews, "execute", return_value=0) as execute,
        ):
            rc, output = run(argv)
            self.assertEqual(rc, 2)
            self.assertIn("Pass --base REF", output.errtext)
            execute.assert_not_called()
            rc, output = run([*argv, "--uncommitted"])
        self.assertEqual(rc, 0, output.errtext)
        request = json.loads(output.text)["request"]
        self.assertEqual((request["base"], request["head"]), (head, head))
        self.assertEqual(RequestStore(ws.state)._read(request["id"])["base"], head)
        execute.assert_called_once()

    def test_request_actions_use_shared_coordinator(self) -> None:
        ws = Workspace(self)
        request = {"id": "req-saved"}
        attempts = [{"id": "run-attempt"}]
        with mock.patch.object(cli.grouped, "GroupedReviews") as factory:
            manager = factory.return_value
            manager.create.return_value = (request, attempts)
            manager.store.list.return_value = [request]
            manager.store.read.return_value = request
            manager.store.hosted.return_value = None
            manager.store.runs.return_value = attempts
            manager.add.return_value = attempts
            manager.retry.return_value = attempts
            manager.execute.return_value = 0
            manager.stop.return_value = {"run-attempt": True}
            for args in (
                ["start", "projects/app", "--base", "HEAD", "--profile", "team-a", "--wait"],
                ["list", "--json"],
                ["_execute", "req-saved", "run-attempt"],
                ["show", "req-saved", "--json"],
                ["add", "req-saved", "--profile", "team-a", "--wait"],
                ["retry", "req-saved", "run-attempt", "--wait"],
                ["stop", "req-saved", "run-attempt"],
            ):
                with self.subTest(args=args):
                    rc, _ = run(ws.argv("request", *args))
                    self.assertEqual(rc, 0)
            self.assertEqual(factory.call_args_list[0].args[2], "active-ctx")
            self.assertIsNone(factory.call_args.args[2])
            manager.create.assert_called_once_with(
                str((ws.root / "projects/app").resolve()), ["team-a"], base="HEAD", local=False, include_untracked=False
            )
            with mock.patch.object(cli.Path, "cwd", return_value=ws.root / "projects/app"):
                self.assertEqual(run(ws.argv("request", "start", ".", "--base", "HEAD", "--profile", "team-a"))[0], 0)
            self.assertEqual(manager.create.call_args.args[0], str((ws.root / "projects/app").resolve()))
            self.assertEqual(manager.execute.call_count, 5)
            self.assertEqual(run(ws.argv("request", "_execute", "req-saved", "wrong-run"))[0], 2)
            self.assertEqual(manager.execute.call_args_list.count(mock.call("req-saved", attempts, wait=True)), 3)
            manager.stop.assert_called_once_with("req-saved", "run-attempt")
            self.assertEqual(
                run(ws.argv("request", "add", "req-saved", "--provider", "pr-agent", "--profile", "local"))[0], 0
            )
            manager.add.assert_called_with("req-saved", "local", provider="pr-agent")


class ParsingTests(unittest.TestCase):
    def test_no_arguments_shows_the_front_page(self) -> None:
        for width in (32, 40, 72, 80):
            output = io.StringIO()
            with (
                self.subTest(width=width),
                mock.patch.object(cli, "console", cli.Console(file=output, width=width, color_system=None)),
            ):
                self.assertEqual(cli.main([]), 0)
                page = output.getvalue()
                self.assertNotIn("…", page)
                self.assertTrue(all(len(line) <= width for line in page.splitlines()))
                for title, command, description in (
                    ("Get started", "setup", "Prepare Git, Docker and the runner"),
                    ("Profiles and usage", "list", "Show profiles and repositories"),
                    ("Profiles and usage", "usage PROFILE", "Check the CodeRabbit allowance"),
                    ("Run reviews", "batch FILE", "Run reviews from a jobs file"),
                ):
                    self.assertLess(page.index(title), page.index(f"fluffle {command}"))
                    self.assertIn(description, " ".join(page.split()))
                self.assertIn("fluffle upstream PROFILE -- help", page)

    def test_short_names_are_aliases(self) -> None:
        self.assertEqual(cli.parse_argv(["runs"]).command, "history")
        self.assertEqual(cli.parse_argv(["dash"]).command, "dashboard")
        self.assertEqual(cli.parse_argv(["check"]).command, "check-config")

    def test_help_lists_completion_and_usage_examples(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit) as exc:
            cli.main(["--help"])
        self.assertEqual(exc.exception.code, 0)
        self.assertIn("completion", output.getvalue())
        self.assertIn("fluffle dash --serve --open", output.getvalue())

    def test_coderabbit_version_uses_the_runner_and_configured_context(self) -> None:
        ws = Workspace(self)
        ws.append_settings("context example-context\n")
        config_file = ws.config().config_file
        args = ["--config", str(config_file), "coderabbit-version"]
        with (
            mock.patch.object(docker, "build_image") as build,
            mock.patch.object(docker, "coderabbit_version", return_value="0.9.7") as version,
        ):
            rc, output = run(args)
        self.assertEqual(rc, 0)
        self.assertEqual(output.text.strip(), "0.9.7")
        build.assert_called_once_with("example-context", docker.IMAGE_TAG, cli._source_dir())
        version.assert_called_once_with("example-context", docker.IMAGE_TAG)

    def test_coderabbit_version_can_use_an_explicit_context_without_settings(self) -> None:
        ws = Workspace(self)
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "coderabbit_version", return_value="0.9.7") as version,
        ):
            rc, _ = run(
                ["--config", str(ws.base / "missing.toml"), "--docker-context", "example-context", "coderabbit-version"]
            )
        self.assertEqual(rc, 0)
        version.assert_called_once_with("example-context", docker.IMAGE_TAG)

    def test_usage_forwards_both_output_modes_without_a_review_mount(self) -> None:
        ws = Workspace(self)
        home = ws.state.auth_home("team-a")
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0) as run_container,
        ):
            for flags in ([], ["--agent"]):
                self.assertEqual(run(ws.argv("usage", "team-a", *flags))[0], 0)
                (command,) = run_container.call_args.args
                self.assertEqual(command[-(1 + len(flags)) :], ["usage", *flags])
                self.assertIn("--pids-limit=1024", command)
                self.assertIn(f"type=bind,source={home},target=/auth-home,readonly", command)
                self.assertFalse(any("/reviews" in part for part in command))

    def test_upstream_refuses_a_checkout_whose_git_metadata_is_broken(self) -> None:
        ws = Workspace(self)
        with (
            mock.patch.object(review, "admit_metadata", return_value=review.MetadataAdmission(False, None)),
            mock.patch.object(docker, "build_image") as build,
            mock.patch.object(docker, "run_container") as launch,
        ):
            rc, output = run(ws.argv("upstream", "--repo", "projects/app", "team-a", "--", "code", "show"))
        self.assertNotEqual(rc, 0)
        self.assertIn("does not link back", output.errtext)
        build.assert_not_called()
        launch.assert_not_called()

    def test_upstream_refuses_a_metadata_change_during_the_image_build(self) -> None:
        ws = Workspace(self)
        with (
            mock.patch.object(
                review,
                "admit_metadata",
                side_effect=[review.MetadataAdmission(True, None), review.MetadataAdmission(True, ws.base / "moved")],
            ),
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container") as launch,
        ):
            rc, output = run(ws.argv("upstream", "--repo", "projects/app", "team-a", "--", "code", "show"))
        self.assertNotEqual(rc, 0)
        self.assertIn("changed while its runner image was being built", output.errtext)
        launch.assert_not_called()

    def test_upstream_refuses_another_valid_git_folder_at_the_same_path(self) -> None:
        ws = Workspace(self)
        first, second = (review.MetadataAdmission(True, None, (1, number)) for number in (10, 11))
        with (
            mock.patch.object(review, "admit_metadata", side_effect=[first, second]),
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container") as launch,
        ):
            rc, output = run(ws.argv("upstream", "--repo", "projects/app", "team-a", "--", "code", "show"))
        self.assertNotEqual(rc, 0)
        self.assertIn("changed while its runner image was being built", output.errtext)
        launch.assert_not_called()

    def test_upstream_passes_arguments_and_exit_status_without_wrapper_output(self) -> None:
        ws = Workspace(self)
        upstream = ["code", "show", "task-example", "--", "review", "--help", "argument with spaces"]
        with (
            mock.patch.object(docker, "build_image") as build,
            mock.patch.object(docker, "run_container", return_value=31) as launch,
        ):
            rc, output = run(ws.argv("upstream", "--repo", "projects/app", "team-a", "--", *upstream))
        self.assertEqual(rc, 31)
        self.assertEqual((output.text, output.errtext), ("", ""))
        build.assert_called_once()
        (command,) = launch.call_args.args
        self.assertEqual(command[-len(upstream) - 1 :], ["upstream", *upstream])
        self.assertIn(f"type=bind,source={ws.root / 'projects/app'},target=/repo,readonly", command)
        self.assertIn(f"type=bind,source={ws.state.auth_home('team-a')},target=/auth-home,readonly", command)

    def test_upstream_explicit_writes_and_auth_changes(self) -> None:
        ws = Workspace(self)
        for options, upstream in [
            (["--repo", "projects/app", "--write-repo", "--persist-home"], ["config", "--agent"]),
            ([], ["auth", "login"]),
            ([], ["auth", "logout"]),
            ([], ["auth", "org"]),
        ]:
            with (
                self.subTest(upstream=upstream),
                mock.patch.object(docker, "build_image"),
                mock.patch.object(docker, "run_container", return_value=0) as launch,
            ):
                self.assertEqual(run(ws.argv("upstream", *options, "team-a", "--", *upstream))[0], 0)
                (command,) = launch.call_args.args
                self.assertIn("FLUFFLE_UPSTREAM_WRITABLE_HOME=1", command)
                self.assertIn(f"type=bind,source={ws.state.auth_home('team-a')},target=/auth-home", command)
                if options:
                    self.assertIn(f"type=bind,source={ws.root / 'projects/app'},target=/repo", command)

    def test_upstream_rejects_implicit_reviews_bad_flags_and_image_updates(self) -> None:
        ws = Workspace(self)
        cases = [
            (["team-a"], "Pass a CodeRabbit command"),
            (["team-a", "--", "review", "--agent"], "Use fluffle review"),
            (["team-a", "--", "--agent"], "explicit CodeRabbit command"),
            (["team-a", "--", "--help", "review"], "explicit CodeRabbit command"),
            (["team-a", "--", "unknown-command"], "explicit CodeRabbit command"),
            (["team-a", "--", "update"], "version pin"),
            (["--write-repo", "team-a", "--", "config"], "--write-repo requires"),
        ]
        with mock.patch.object(docker, "build_image") as build:
            for tail, warning in cases:
                with self.subTest(tail=tail):
                    rc, output = run(ws.argv("upstream", *tail))
                    self.assertEqual(rc, cli.EXIT_USAGE)
                    self.assertIn(warning, output.errtext)
            build.assert_not_called()

    def test_upstream_accepts_top_level_help_and_version_flags(self) -> None:
        ws = Workspace(self)
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0) as launch,
        ):
            for flag in ("--help", "--version"):
                self.assertEqual(run(ws.argv("upstream", "team-a", "--", flag))[0], 0)
                self.assertEqual(launch.call_args.args[0][-2:], ["upstream", flag])

    def test_login_and_upstream_refuse_an_api_key_on_the_docker_command_line(self) -> None:
        ws = Workspace(self)
        key = "synthetic-" + "value"
        cases = (
            ["login", "team-a", "--", "--api-key", key],
            ["login", "team-a", "--", f"--api-key={key}"],
            ["upstream", "team-a", "--", "auth", "login", "--api-key", key],
            ["upstream", "--repo", "projects/app", "team-a", "--", "auth", "login", f"--api-key={key}"],
        )
        with (
            mock.patch.object(docker, "build_image") as build,
            mock.patch.object(docker, "run_container") as launch,
            mock.patch.object(docker, "probe_status") as probe,
        ):
            for argv in cases:
                with self.subTest(argv=argv[:2]):
                    rc, output = run(ws.argv(*argv))
                    self.assertEqual(rc, cli.EXIT_USAGE)
                    self.assertIn("Do not pass --api-key here", output.errtext)
                    self.assertIn("--api-key-file", output.errtext)
                    self.assertNotIn(key, output.text + output.errtext)
        build.assert_not_called()
        launch.assert_not_called()
        probe.assert_not_called()

    def test_review_and_upstream_refuse_a_checkout_that_holds_the_state_folder(self) -> None:
        ws = Workspace(self)
        repo = ws.root / "projects" / "app"
        for state_dir in (repo / ".fluffle-state", repo):
            argv = ["--config", str(ws.conf), "--state-dir", str(state_dir)]
            cases = (
                ["review", "projects/app", "--dry-run", "--", "--uncommitted"],
                ["review", "projects/app"],
                ["upstream", "--repo", "projects/app", "team-a", "--", "config"],
            )
            for case in cases:
                with (
                    self.subTest(state=state_dir.name, case=case[:2]),
                    mock.patch.object(docker, "build_image"),
                    mock.patch.object(docker, "run_container") as launch,
                ):
                    rc, output = run([*argv, *case])
                    self.assertEqual(rc, cli.EXIT_USAGE)
                    self.assertIn("state folder", output.errtext)
                    self.assertIn("Move the state folder outside the repository", output.errtext)
                    self.assertNotIn("--mount", output.text)
                    launch.assert_not_called()

    def test_help_after_a_positional_does_not_load_profile_settings(self) -> None:
        for argv in (["review", "repo", "--help"], ["login", "team-a", "-h"]):
            with self.subTest(argv=argv), mock.patch.object(cli, "_load") as load:
                with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit) as exc:
                    cli.main(argv)
                self.assertEqual(exc.exception.code, 0)
                self.assertIn(f"usage: fluffle {argv[0]}", output.getvalue())
                load.assert_not_called()

    def test_login_separator_preserves_help_for_coderabbit(self) -> None:
        args = cli.parse_argv(["login", "team-a", "--", "--help"])
        self.assertEqual(args.login_args[-1:], ["--help"])

    def test_login_relogin_option_is_local_before_or_after_the_profile(self) -> None:
        for argv in (
            ["login", "--relogin", "team-a"],
            ["login", "team-a", "--relogin"],
            ["login", "team-a", "--relogin", "--", "--flag"],
            ["--config", "login", "login", "team-a", "--relogin"],
        ):
            with self.subTest(argv=argv):
                args = cli.parse_argv(argv)
                self.assertTrue(args.relogin)
                self.assertEqual(args.profile, "team-a")
                if "--" in argv:
                    self.assertEqual(args.login_args, ["--flag"])

        for argv, forwarded in (
            (["login", "team-a", "--relogin", "--", "--relogin"], ["--relogin"]),
            (["login", "team-a", "--relogin", "--", "--", "x"], ["--", "x"]),
        ):
            with self.subTest(argv=argv):
                args = cli.parse_argv(argv)
                self.assertTrue(args.relogin)
                self.assertEqual(args.login_args, forwarded)

    def test_login_removes_every_local_relogin_before_the_separator(self) -> None:
        args = cli.parse_argv(["login", "--relogin", "team-a", "--relogin", "--", "--flag"])
        self.assertTrue(args.relogin)
        self.assertEqual(args.profile, "team-a")
        self.assertEqual(args.login_args, ["--flag"])

    def test_login_forwards_relogin_after_the_separator(self) -> None:
        args = cli.parse_argv(["login", "team-a", "--relogin", "--", "--relogin"])
        self.assertTrue(args.relogin)
        self.assertEqual(args.login_args, ["--relogin"])

    def test_login_accepts_a_separator_before_a_normal_profile(self) -> None:
        args = cli.parse_argv(["login", "--", "team-a", "--", "--help"])
        self.assertEqual(args.profile, "team-a")
        self.assertEqual(args.login_args, ["--help"])

    def test_login_keeps_a_literal_separator_after_the_profile(self) -> None:
        args = cli.parse_argv(["login", "team-a", "--", "--", "x"])
        self.assertEqual(args.profile, "team-a")
        self.assertEqual(args.login_args, ["--", "x"])

    def test_login_separator_rules_for_forwarded_arguments(self) -> None:
        cases = (
            (["login", "team-a", "--", "--flag"], False, ["--flag"]),
            (["login", "team-a", "--", "--", "x"], False, ["--", "x"]),
            (["login", "team-a", "--", "x"], False, ["x"]),
            (["login", "--relogin", "team-a", "--relogin", "--", "--flag"], True, ["--flag"]),
            (["login", "--", "team-a", "--", "x"], False, ["x"]),
        )
        for argv, relogin, forwarded in cases:
            with self.subTest(argv=argv):
                args = cli.parse_argv(argv)
                self.assertEqual(args.relogin, relogin)
                self.assertEqual(args.login_args, forwarded)

    def test_login_keeps_the_separator_when_tokens_precede_the_forwarded_arguments(self) -> None:
        args = cli.parse_argv(["login", "team-a", "--flag", "--", "-value"])
        self.assertEqual(args.profile, "team-a")
        self.assertEqual(args.login_args, ["--flag", "--", "-value"])
        args = cli.parse_argv(["login", "team-a", "--flag", "--", "--", "x"])
        self.assertEqual(args.login_args, ["--flag", "--", "--", "x"])

    def test_login_separator_makes_relogin_a_profile_name_not_a_flag(self) -> None:
        args = cli.parse_argv(["login", "--", "--relogin", "team-a"])
        self.assertFalse(args.relogin)
        self.assertEqual(args.profile, "--relogin")
        self.assertEqual(args.login_args, ["team-a"])

    def test_long_options_must_be_spelled_in_full(self) -> None:
        for argv in (["--conf", "x", "login", "team-a"], ["login", "--relog", "team-a"]):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exc:
                    cli.parse_argv(argv)
                self.assertEqual(exc.exception.code, 2)

    def test_full_config_name_takes_login_as_its_value(self) -> None:
        args = cli.parse_argv(["--config", "login", "login", "--", "team-a"])
        self.assertEqual(args.command, "login")
        self.assertEqual(args.config, Path("login"))
        self.assertEqual(args.profile, "team-a")

    def test_completion_scripts_do_not_load_configuration(self) -> None:
        signatures = {
            "bash": "complete ",
            "zsh": "#compdef fluffle",
            "fish": "complete --command fluffle",
            "powershell": "Register-ArgumentCompleter",
        }
        with mock.patch.object(cli, "_load") as load:
            for shell, signature in signatures.items():
                with self.subTest(shell=shell):
                    rc, output = run(["completion", shell])
                    self.assertEqual(rc, 0)
                    self.assertIn(signature, output.text)
            load.assert_not_called()

    def test_invalid_review_option_reports_a_usage_error(self) -> None:
        rc, output = run(["review", "repo", "--max-files", "invalid"])
        self.assertEqual(rc, cli.EXIT_USAGE)
        self.assertIn("--max-files needs a whole number", output.errtext)

    def test_review_options_after_the_repo_go_to_coderabbit(self) -> None:
        args = cli.parse_argv(["review", "repo", "--dry-run", "--base", "main"])
        self.assertTrue(args.dry_run)
        self.assertIn("--base", args.review_args)

    def test_review_separator_preserves_help_for_coderabbit(self) -> None:
        args = cli.parse_argv(["review", "repo", "--", "--help"])
        self.assertEqual(args.review_args, ["--help"])

    def test_review_tail_after_double_dash_is_passed_verbatim(self) -> None:
        args = cli.parse_argv(["review", "repo", "--", "--dry-run", "--weird"])
        self.assertFalse(args.dry_run)
        self.assertEqual(args.review_args[-2:], ["--dry-run", "--weird"])

    def test_timezone_names_are_checked(self) -> None:
        self.assertEqual(cli._resolve_tz("UTC").utcoffset(None).total_seconds(), 0)
        self.assertIsNotNone(cli._resolve_tz(None))
        with self.assertRaises(ConfigError):
            cli._resolve_tz("Not/AZone")

    def test_split_review_args_moves_runner_flags_out(self) -> None:
        import argparse

        ns = argparse.Namespace(
            review_args=["--dry-run", "--wait", "--profile", "x", "--max-files", "9", "--base", "main"],
            profile=None,
            wait=False,
            dry_run=False,
            preflight=False,
            max_files=150,
        )
        cli.split_review_args(ns)
        self.assertTrue(ns.dry_run)
        self.assertTrue(ns.wait)
        self.assertEqual(ns.profile, "x")
        self.assertEqual(ns.max_files, 9)
        self.assertEqual(ns.review_args, ["--base", "main"])


class SettingsLookupTests(unittest.TestCase):
    def test_config_path_order(self) -> None:
        import argparse

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {}, clear=False):
            explicit = Path(tmp) / "explicit.toml"
            self.assertEqual(cli._config_path(argparse.Namespace(config=explicit, command="list")), explicit)
            with mock.patch.dict(os.environ, {"FLUFFLE_CONFIG": str(Path(tmp) / "env.toml")}):
                self.assertEqual(cli._config_path(argparse.Namespace(config=None, command="list")).name, "env.toml")
            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch.object(cli.Path, "is_file", return_value=True),
                mock.patch.object(cli, "legacy_settings", return_value=None),
                mock.patch.object(cli.Path, "home", return_value=Path(tmp)),
            ):
                self.assertEqual(
                    cli._config_path(argparse.Namespace(config=None, command="list")),
                    Path(tmp) / ".fluffle" / "config.toml",
                )
            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch.object(cli.Path, "is_file", return_value=False),
                mock.patch.object(cli.Path, "home", return_value=Path(tmp)),
            ):
                self.assertEqual(
                    cli._config_path(argparse.Namespace(config=None, command="list")),
                    Path(tmp) / ".fluffle" / "config.toml",
                )

    def test_user_config_and_state_share_the_home_folder_on_every_platform(self) -> None:
        root = Path.home() / ".fluffle"
        self.assertEqual(cli.user_config_dir("posix", {"XDG_CONFIG_HOME": "/xdg/config"}), root)
        self.assertEqual(cli.user_state_dir("posix", {"XDG_STATE_HOME": "/xdg/state"}), root / "state")
        windows = {"APPDATA": "C:/AppData", "LOCALAPPDATA": "C:/Local"}
        self.assertEqual(cli.user_config_dir("nt", windows), root)
        self.assertEqual(cli.user_state_dir("nt", windows), root / "state")
        self.assertEqual(cli.user_config_dir("nt", {}), root)

    def test_source_dir_is_the_packaged_image_unless_overridden(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(cli._source_dir().name, "image")
        with mock.patch.dict(os.environ, {"FLUFFLE_SOURCE": "/some/where"}):
            self.assertEqual(cli._source_dir(), Path("/some/where").resolve())

    def test_docker_context_from_flag_or_environment(self) -> None:
        import argparse

        self.assertEqual(cli._docker_context(argparse.Namespace(docker_context="flag")), "flag")
        with mock.patch.dict(os.environ, {"FLUFFLE_DOCKER_CONTEXT": "env"}):
            self.assertEqual(cli._docker_context(argparse.Namespace(docker_context=None)), "env")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(cli._docker_context(argparse.Namespace(docker_context=None)))


class StatusAndListTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)

    def test_list_shows_profiles_and_repositories(self) -> None:
        rc, cap = run(self.ws.argv("list", "--no-auth-check"))
        self.assertEqual(rc, 0)
        self.assertIn("team-a", cap.text)
        self.assertIn("projects/app", cap.text)

    def test_list_json_with_auth_check(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "probe_status", return_value=(True, None)),
        ):
            rc, cap = run(self.ws.argv("list", "--json"))
        rows = json.loads(cap.text)
        self.assertEqual(rc, 0)
        self.assertEqual(rows[0]["auth"], "signed in")
        self.assertEqual(rows[0]["repositories"], ["projects/app"])

    def test_list_shows_not_signed_in_and_full_profiles(self) -> None:
        self.ws.stamp("team-a", 2)
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "probe_status", return_value=(False, None)),
        ):
            rc, cap = run(self.ws.argv("list"))
        self.assertEqual(rc, 0)
        self.assertIn("not signed in", cap.text)

    def test_status_per_profile_with_and_without_account(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "probe_status", return_value=(True, "Account: a@b")),
        ):
            rc, cap = run(self.ws.argv("status", "--show-account"))
            self.assertIn("signed in (Account: a@b)", cap.text)
            rc2, cap2 = run(self.ws.argv("status", "team-a"))
        self.assertEqual((rc, rc2), (0, 0))
        self.assertIn("signed in", cap2.text)
        self.assertNotIn("(Account", cap2.text)

    def test_status_shows_not_signed_in(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "probe_status", return_value=(False, None)),
        ):
            _, cap = run(self.ws.argv("status"))
        self.assertIn("not signed in", cap.text)

    def test_status_show_account_without_an_account_line(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "probe_status", return_value=(True, None)),
        ):
            _, cap = run(self.ws.argv("status", "--show-account"))
        self.assertIn("signed in", cap.text)
        self.assertNotIn("(", cap.text)

    def test_unknown_profile_is_a_usage_error(self) -> None:
        with mock.patch.object(docker, "build_image"):
            rc, cap = run(self.ws.argv("status", "nope"))
        self.assertEqual(rc, 2)
        self.assertIn("Unknown profile", cap.errtext)


class HistoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)

    def test_empty_history_points_at_review(self) -> None:
        rc, cap = run(self.ws.argv("history"))
        self.assertEqual(rc, 0)
        self.assertIn("No reviews have run yet", cap.text)

    def test_history_table_and_json(self) -> None:
        self.ws.state.append_run(
            {
                "request_id": "20261201T120000Z-1-1",
                "started_at_utc": "2026-12-01T12:00:00Z",
                "finished_at_utc": "2026-12-01T12:05:00Z",
                "profile": "team-a",
                "repository": "projects/app",
                "branch": "main",
                "output_path": "",
                "exit_code": "0",
                "result": "success",
            }
        )
        self.ws.state.append_run(
            {
                "request_id": "20261201T130000Z-2-2",
                "started_at_utc": "not-a-time",
                "profile": "team-a",
                "repository": "projects/app",
                "branch": "x",
                "exit_code": "1",
                "result": "failure",
            }
        )
        rc, cap = run(self.ws.argv("runs", "--wide", "-n", "5"))
        self.assertEqual(rc, 0)
        self.assertIn("20261201T120000Z-1-1", cap.text)
        self.assertIn("not-a-time", cap.text)
        rc, cap = run(self.ws.argv("history", "--json"))
        self.assertEqual(len(json.loads(cap.text)), 2)

    def test_history_rejects_a_non_positive_count(self) -> None:
        rc, _ = run(self.ws.argv("history", "-n", "0"))
        self.assertEqual(rc, 2)

    def test_local_time_falls_back_to_the_raw_text(self) -> None:
        self.assertEqual(cli._local_time("bad"), "bad")
        self.assertTrue(cli._local_time("2026-12-01T12:00:00Z").startswith("01 Dec"))


class CheckConfigAndDoctorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)

    def test_check_config_includes_review_limits(self) -> None:
        (self.ws.state.root / "reviewers.toml").write_text("max_parallel = 3")
        rc, cap = run(self.ws.argv("check-config"))
        self.assertEqual(rc, 0)
        self.assertIn("Up to 3 reviewers", cap.text)

    def test_check_config_lists_mappings(self) -> None:
        rc, cap = run(self.ws.argv("check-config"))
        self.assertEqual(rc, 0)
        self.assertIn("profile team-a: 2/hour, 1 repo(s)", cap.text)

    def test_doctor_passes_on_a_good_setup(self) -> None:
        with mock.patch.object(docker, "check_daemon", return_value=(True, "29")):
            rc, cap = run(self.ws.argv("doctor"))
        self.assertIn("[PASS] Docker daemon", cap.text)
        self.assertIn("Dockerfile present", cap.text)
        self.assertIn(f"settings file: {self.ws.conf.resolve()}", cap.text)
        self.assertIn(rc, (0, 1))

    def test_doctor_does_not_warn_about_a_release_install(self) -> None:
        with (
            mock.patch.object(docker, "check_daemon", return_value=(True, "29")),
            mock.patch.object(cli, "_install_origin", return_value=None),
        ):
            _, cap = run(self.ws.argv("doctor"))
        self.assertNotIn("editable checkout", cap.text)
        self.assertIn("[PASS] Docker daemon", cap.text)

    def test_doctor_fails_without_docker_and_reports_a_bad_config(self) -> None:
        with mock.patch.object(docker, "check_daemon", return_value=(False, "down")):
            rc, cap = run(["--config", str(self.ws.base / "missing.toml"), "doctor"])
        self.assertEqual(rc, 1)
        self.assertIn("[FAIL] Docker daemon: down", cap.text)
        self.assertIn("[FAIL]", cap.text)

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits cannot be set on Windows")
    def test_doctor_with_a_loaded_config_checks_state_permissions(self) -> None:
        self.ws.state_dir.mkdir(exist_ok=True)
        os.chmod(self.ws.state_dir, 0o755)
        posix_os = types.SimpleNamespace(name="posix", environ=os.environ, path=os.path, kill=os.kill)
        with (
            mock.patch.object(docker, "check_daemon", return_value=(True, "29")),
            mock.patch.object(cli, "os", posix_os),
        ):
            _, cap = run(self.ws.argv("doctor"))
        self.assertIn("readable by others", cap.text)
        os.chmod(self.ws.state_dir, 0o700)
        with mock.patch.object(docker, "check_daemon", return_value=(True, "29")):
            _, cap = run(self.ws.argv("doctor"))
        self.assertIn("state directory permissions", cap.text)

    def test_doctor_warns_on_non_posix_and_missing_dockerfile(self) -> None:
        windows_os = types.SimpleNamespace(name="nt", environ=os.environ, path=os.path, kill=os.kill)
        with (
            mock.patch.object(docker, "check_daemon", return_value=(True, "29")),
            mock.patch.object(cli, "os", windows_os),
            mock.patch.dict(os.environ, {"FLUFFLE_SOURCE": "/nonexistent-dir"}),
        ):
            rc, cap = run(self.ws.argv("doctor"))
        self.assertIn("no POSIX permission bits", cap.text)
        self.assertIn("Dockerfile not found", cap.text)
        self.assertEqual(rc, 1)


class LoginTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)

    def test_already_signed_in_is_reused(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "probe_status", return_value=(True, None)),
        ):
            rc, cap = run(self.ws.argv("login", "team-a"))
        self.assertEqual(rc, 0)
        self.assertIn("already signed in", cap.text)

    def test_relogin_logs_out_before_starting_a_new_browser_login(self) -> None:
        statuses = iter([(True, None), (False, None), (True, None)])
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "probe_status", side_effect=lambda *a: next(statuses)),
            mock.patch.object(docker, "upstream_command", return_value=["docker", "logout"]) as logout,
            mock.patch.object(docker, "login_command", return_value=["docker", "login"]) as login,
            mock.patch.object(docker, "run_container", side_effect=[0, 0]) as run_container_mock,
        ):
            rc, cap = run(self.ws.argv("login", "team-a", "--relogin"))
        self.assertEqual(rc, 0)
        self.assertIn("Signing out the saved CodeRabbit session", cap.text)
        self.assertIn("signed in.", cap.text)
        self.assertEqual(
            run_container_mock.call_args_list,
            [mock.call(["docker", "logout"]), mock.call(["docker", "login"])],
        )
        self.assertEqual(logout.call_args.kwargs["upstream_args"], ["auth", "logout"])
        self.assertFalse(logout.call_args.kwargs["write_repo"])
        self.assertTrue(logout.call_args.kwargs["writable_home"])
        login.assert_called_once()

    def test_relogin_stops_if_saved_session_cannot_be_cleared(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "probe_status", return_value=(True, None)),
            mock.patch.object(docker, "upstream_command", return_value=["docker", "logout"]),
            mock.patch.object(docker, "run_container", return_value=0),
            mock.patch.object(docker, "login_command") as login,
        ):
            rc, cap = run(self.ws.argv("login", "team-a", "--relogin"))
        self.assertEqual(rc, cli.EXIT_NOT_LOGGED_IN)
        self.assertIn("Could not clear the saved session", cap.text)
        login.assert_not_called()

    def test_relogin_stops_if_logout_command_fails(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "probe_status", return_value=(True, None)),
            mock.patch.object(docker, "upstream_command", return_value=["docker", "logout"]),
            mock.patch.object(docker, "run_container", return_value=1),
            mock.patch.object(docker, "login_command") as login,
        ):
            rc, cap = run(self.ws.argv("login", "team-a", "--relogin"))
        self.assertEqual(rc, cli.EXIT_NOT_LOGGED_IN)
        self.assertIn("stopping before a new login", cap.text)
        login.assert_not_called()

    def test_login_flow_runs_the_browser_container(self) -> None:
        statuses = iter([(False, None), (True, None)])
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "probe_status", side_effect=lambda *a: next(statuses)),
            mock.patch.object(docker, "login_command", return_value=["docker", "login"]) as cmd,
            mock.patch.object(docker, "run_container", return_value=0),
        ):
            rc, cap = run(self.ws.argv("login", "team-a", "--", "--flag"))
        self.assertEqual(rc, 0)
        self.assertIn("signed in.", cap.text)
        self.assertEqual(cmd.call_args.args[-1], ["--flag"])

    def test_login_forwards_a_literal_second_separator(self) -> None:
        statuses = iter([(True, None), (False, None), (True, None)])
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "probe_status", side_effect=lambda *a: next(statuses)),
            mock.patch.object(docker, "login_command", return_value=["docker", "login"]) as cmd,
            mock.patch.object(docker, "run_container", return_value=0),
        ):
            rc, _ = run(self.ws.argv("login", "team-a", "--relogin", "--", "--", "x"))
        self.assertEqual(rc, 0)
        self.assertEqual(cmd.call_args.args[-1], ["--", "x"])

    def test_login_that_does_not_complete_is_reported(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "probe_status", return_value=(False, None)),
            mock.patch.object(docker, "login_command", return_value=["docker"]),
            mock.patch.object(docker, "run_container", return_value=1),
        ):
            rc, cap = run(self.ws.argv("login", "team-a"))
        self.assertEqual(rc, cli.EXIT_NOT_LOGGED_IN)
        self.assertIn("NOT signed in", cap.text)

    def test_login_for_unknown_profile(self) -> None:
        rc, _ = run(self.ws.argv("login", "nobody"))
        self.assertEqual(rc, 2)


class ReviewCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)

    def test_dry_run_prints_the_container_command_and_spends_nothing(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container") as run_container,
        ):
            rc, cap = run(self.ws.argv("review", str(self.ws.root / "projects/app"), "--dry-run"))
        self.assertEqual(rc, 0)
        self.assertIn("docker", cap.out.getvalue() + cap.text)
        run_container.assert_not_called()
        self.assertEqual(len(self.ws.state.window_stamps("team-a")), 0)

    def test_dry_run_shows_the_runner_limits_from_profiles_conf(self) -> None:
        repo = str(self.ws.root / "projects/app")
        with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container"):
            rc, cap = run(self.ws.argv("review", repo, "--dry-run"))
            self.assertEqual(rc, 0)
            self.assertIn("--memory=4g --cpus=2 --pids-limit=1024", cap.out.getvalue() + cap.text)
            self.ws.append_settings("runner-limits memory=8g cpus=none pids=2048\n")
            rc, cap = run(self.ws.argv("review", repo, "--dry-run"))
        self.assertEqual(rc, 0)
        printed = cap.out.getvalue() + cap.text
        self.assertIn("--memory=8g --pids-limit=2048", printed)
        self.assertNotIn("--cpus", printed)

    def test_invalid_runner_limits_stop_before_docker(self) -> None:
        self.ws.conf.write_text(self.ws.conf.read_text(encoding="utf-8") + '\n[runner-limits]\nmemory = "lots"\n')
        with mock.patch.object(docker, "build_image") as build, mock.patch.object(docker, "run_container") as launch:
            rc, cap = run(self.ws.argv("review", str(self.ws.root / "projects/app")))
        self.assertNotEqual(rc, 0)
        self.assertIn("runner-limits: runner memory must be a whole number of megabytes or gigabytes", cap.errtext)
        build.assert_not_called()
        launch.assert_not_called()

    def test_full_review_records_the_run(self) -> None:
        with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container", return_value=0):
            rc, _ = run(self.ws.argv("review", str(self.ws.root / "projects/app")))
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.ws.state.read_runs()), 1)

    def test_stop_at_the_end_of_review_policy_wait_prevents_docker_launch(self) -> None:
        rid = "20261201T120000Z-12-12"
        (self.ws.state.root / "reviewers.toml").write_text("", encoding="utf-8")

        @contextlib.contextmanager
        def slot(state, cancel):
            self.assertFalse(cancel.is_set())
            rc, cap = run(self.ws.argv("stop", rid))
            self.assertEqual(rc, 0)
            self.assertIn("Cancel requested", cap.text)
            yield True

        with (
            mock.patch.dict(os.environ, {DASHBOARD_REQUEST_ID_ENV: rid}),
            mock.patch.object(policy.Policy, "slot", side_effect=slot),
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "stop_container") as stop,
            mock.patch.object(docker, "run_container") as launch,
        ):
            rc, _ = run(self.ws.argv("review", str(self.ws.root / "projects/app")))
        self.assertEqual(rc, cli.EXIT_INTERRUPTED)
        self.assertIsNone(self.ws.state.running_info(rid))
        stop.assert_not_called()
        launch.assert_not_called()

    def test_policy_checks_are_recreated_on_standalone_quota_retry(self) -> None:
        (self.ws.state.root / "reviewers.toml").write_text("", encoding="utf-8")
        with (
            mock.patch.object(policy.Policy, "slot", side_effect=lambda *_: contextlib.nullcontext(True)),
            mock.patch.object(policy.CheckSet, "run", autospec=True, return_value={}) as checks,
            mock.patch.object(review, "_poll_for_slot"),
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "measure_container", return_value=contextlib.nullcontext({})),
            mock.patch.object(docker, "run_container", side_effect=[review.EXIT_QUOTA, 0]),
        ):
            rc, _ = run(self.ws.argv("review", "--wait", str(self.ws.root / "projects/app")))
        self.assertEqual(rc, 0)
        first, second = checks.call_args_list
        self.assertIsNot(first.args[0], second.args[0])
        self.assertNotIn("committed_head", first.kwargs)
        self.assertEqual(len(self.ws.state.read_runs()), 1)

    def test_committed_review_passes_head_to_policy_checks(self) -> None:
        (self.ws.state.root / "reviewers.toml").write_text("", encoding="utf-8")
        repo = self.ws.root / "projects/app"
        git(repo, "init", "--template=")
        git(repo, "config", "user.email", "alice@example.com")
        git(repo, "config", "user.name", "alice-example")
        git(repo, "commit", "--allow-empty", "-qm", "base")
        head = git(repo, "rev-parse", "HEAD")

        with (
            mock.patch.object(policy.Policy, "slot", side_effect=lambda *_: contextlib.nullcontext(True)),
            mock.patch.object(policy.CheckSet, "run", return_value={}) as checks,
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "measure_container", return_value=contextlib.nullcontext({})),
            mock.patch.object(docker, "run_container", return_value=0),
        ):
            rc, _ = run(self.ws.argv("review", str(repo), "--", "--committed", "--base-commit", head))
        self.assertEqual(rc, 0)
        self.assertEqual(checks.call_args.kwargs["committed_head"], head)

    def test_policy_review_classifies_marker_only_docker_abort_as_interrupted(self) -> None:
        (self.ws.state.root / "reviewers.toml").write_text("", encoding="utf-8")
        rid = "20261201T120000Z-12-12"

        def abort(_, *, on_abort, cancellation, **options):
            self.assertEqual(self.ws.state.running_info(rid)["status"], "running")
            self.ws.state.request_cancel(rid)
            self.assertTrue(cancellation.is_set())
            self.assertTrue(on_abort())
            return 17

        with (
            mock.patch.dict(os.environ, {DASHBOARD_REQUEST_ID_ENV: rid}),
            mock.patch.object(policy.Policy, "slot", return_value=contextlib.nullcontext(True)),
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "measure_container", return_value=contextlib.nullcontext({})),
            mock.patch.object(docker, "run_container", side_effect=abort),
            mock.patch.object(docker, "stop_container", return_value=True),
        ):
            rc, _ = run(self.ws.argv("review", str(self.ws.root / "projects/app")))
        self.assertEqual(rc, cli.EXIT_INTERRUPTED)
        self.assertEqual(self.ws.state.read_runs()[-1]["result"], "interrupted")

    def test_code_review_runs_when_the_scan_folder_is_unavailable(self) -> None:
        image = "sha256:" + "a" * 64
        (self.ws.state.root / "reviewers.toml").write_text(f'[images]\nruff = "{image}"\n', encoding="utf-8")
        with (
            mock.patch.object(policy, "scan_folder", side_effect=TimeoutError("busy")),
            mock.patch.object(policy.Policy, "slot", return_value=contextlib.nullcontext(True)),
            mock.patch.object(docker, "scanner_host", return_value=docker.DEFAULT_SCANNER_HOST),
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "measure_container", return_value=contextlib.nullcontext({})),
            mock.patch.object(docker, "run_container", return_value=0) as container,
        ):
            rc, _ = run(self.ws.argv("review", str(self.ws.root / "projects/app")))
        self.assertEqual(rc, 0)
        container.assert_called_once()

    def test_review_of_an_unknown_path_is_a_usage_error(self) -> None:
        rc, cap = run(self.ws.argv("review", str(self.ws.root / "nope")))
        self.assertEqual(rc, 2)
        self.assertIn("does not exist", cap.errtext)

    def test_docker_errors_are_reported_as_failures(self) -> None:
        with mock.patch.object(docker, "build_image", side_effect=docker.DockerError("no docker")):
            rc, cap = run(self.ws.argv("review", str(self.ws.root / "projects/app")))
        self.assertEqual(rc, 1)
        self.assertIn("no docker", cap.errtext)

    def test_keyboard_interrupt_is_reported(self) -> None:
        with mock.patch.dict(cli.COMMANDS, {"review": mock.Mock(side_effect=KeyboardInterrupt)}):
            rc, cap = run(self.ws.argv("review", "x"))
        self.assertEqual(rc, cli.EXIT_INTERRUPTED)
        self.assertIn("interrupted", cap.errtext)

    def test_os_errors_are_reported(self) -> None:
        with mock.patch.dict(cli.COMMANDS, {"review": mock.Mock(side_effect=OSError("disk"))}):
            rc, cap = run(self.ws.argv("review", "x"))
        self.assertEqual(rc, 1)
        self.assertIn("disk", cap.errtext)


class BatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self, limit=2)
        self.ws.add_repo("projects/second")
        self.ws.add_repo("projects/third")
        self.ws.append_settings("repo projects/second team-a\nrepo projects/third team-a\n")
        self.conf_text = self.ws.conf.read_text(encoding="utf-8")
        self.jobs = self.ws.base / "jobs.txt"
        self.jobs.write_text(
            "\n".join(
                shlex.quote(str(self.ws.root / name)) for name in ("projects/app", "projects/second", "projects/third")
            )
            + "\n",
            encoding="utf-8",
        )

    def test_by_default_jobs_over_target_are_sent_without_waiting(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(review, "run_review", return_value=0) as run_review,
        ):
            rc, _ = run(self.ws.argv("batch", str(self.jobs)))
        self.assertEqual(run_review.call_count, 3)
        self.assertEqual(rc, 0)
        self.assertFalse(run_review.call_args.kwargs["wait"])

    def test_with_wait_every_job_is_queued(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(review, "run_review", return_value=0) as run_review,
        ):
            rc, _ = run(self.ws.argv("batch", str(self.jobs), "--wait", "--jobs", "2"))
        self.assertEqual(run_review.call_count, 3)
        self.assertTrue(run_review.call_args.kwargs["wait"])
        self.assertEqual(rc, 0)

    def test_failures_set_the_exit_code(self) -> None:
        with mock.patch.object(docker, "build_image"), mock.patch.object(review, "run_review", return_value=1):
            rc, cap = run(self.ws.argv("batch", str(self.jobs), "--wait"))
        self.assertEqual(rc, 1)
        self.assertIn("exit 1", cap.text)

    def test_invalid_batch_flags_are_rejected_before_reviews_start(self) -> None:
        for flag in (
            "--dry-run",
            "--wait",
            "--profile=team-b",
            "--max-files=5",
            "--preflight",
            "--jobs",
            "--api-key-file=k",
        ):
            with self.subTest(flag=flag), mock.patch.object(review, "run_review") as run_review:
                self.jobs.write_text(
                    f"{shlex.quote(str(self.ws.root / 'projects/app'))} --agent {flag}\n", encoding="utf-8"
                )
                rc, cap = run(self.ws.argv("batch", str(self.jobs)))
                self.assertEqual(rc, 2)
                self.assertIn("jobs line 1", cap.errtext)
                run_review.assert_not_called()
        rc, cap = run(self.ws.argv("batch", str(self.jobs), "--jobs", "0"))
        self.assertEqual(rc, 2)
        self.assertIn("positive", cap.errtext)

    def test_one_failed_job_keeps_other_results(self) -> None:
        with mock.patch.object(
            review, "run_review", side_effect=[ConfigError("bad base"), docker.DockerError("offline"), 0]
        ):
            rc, cap = run(self.ws.argv("batch", str(self.jobs), "--wait", "--jobs", "1"))
        self.assertEqual(rc, 2)
        self.assertIn("bad base", cap.errtext)
        self.assertIn("offline", cap.errtext)
        self.assertIn("exit 0", cap.text)
        self.assertIn("exit 1", cap.text)
        self.assertIn("exit 2", cap.text)

    def test_batch_interrupt_cancels_active_waiting_and_unstarted_jobs(self) -> None:
        self.ws.state.ensure_profile("team-b")

        self.ws.stamp("team-b", 2)
        self.jobs.write_text(
            f"{shlex.quote(str(self.ws.root / 'projects/app'))}\n"
            f"{shlex.quote(str(self.ws.root / 'projects/second'))} --profile team-b\n"
            f"{shlex.quote(str(self.ws.root / 'projects/third'))}\n",
            encoding="utf-8",
        )
        started = Event()
        waiting = Event()
        result = Future.result
        mark_running = State.mark_running

        def mark(state, request_id, info):
            mark_running(state, request_id, info)
            if info["status"] == "waiting":
                waiting.set()

        first = True

        def interrupt(future):
            nonlocal first
            if first:
                first = False
                self.assertTrue(started.wait(5))
                self.assertTrue(waiting.wait(5))
                raise KeyboardInterrupt
            return result(future, timeout=5)

        def run_container(_cmd, *, log_path, on_abort, cancellation):
            started.set()
            self.assertTrue(cancellation.wait(5))
            on_abort()
            return 143

        with (
            mock.patch.object(Future, "result", interrupt),
            mock.patch.object(State, "mark_running", mark),
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", side_effect=run_container) as container,
            mock.patch.object(docker, "stop_container", return_value=True) as stop,
        ):
            rc, cap = run(self.ws.argv("batch", str(self.jobs), "--wait", "--jobs", "2"))
        self.assertEqual(rc, 130)
        self.assertEqual(sum(line.lstrip().startswith("exit 130") for line in cap.text.splitlines()), 3)
        container.assert_called_once()
        stop.assert_called_once()
        self.assertEqual(self.ws.state.list_running(), [])
        self.assertEqual([row["result"] for row in self.ws.state.read_runs()], ["interrupted"])

    def test_batch_reports_provider_refusal_for_a_full_profile(self) -> None:
        self.ws.stamp("team-a", 2)
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(review, "run_review", return_value=review.EXIT_RATE_LIMITED) as run_review,
        ):
            rc, cap = run(self.ws.argv("batch", str(self.jobs)))
        self.assertEqual(run_review.call_count, 3)
        self.assertEqual(rc, review.EXIT_RATE_LIMITED)
        self.assertIn("exit 76", cap.text)

    def test_an_empty_jobs_file_is_an_error(self) -> None:
        self.jobs.write_text("# nothing\n", encoding="utf-8")
        rc, cap = run(self.ws.argv("batch", str(self.jobs)))
        self.assertEqual(rc, 2)
        self.assertIn("no jobs", cap.errtext)

    def test_a_success_when_all_jobs_run(self) -> None:
        self.ws.stamp("team-a", 0)
        self.jobs.write_text(f"{shlex.quote(str(self.ws.root / 'projects/app'))}\n", encoding="utf-8")
        with mock.patch.object(docker, "build_image"), mock.patch.object(review, "run_review", return_value=0):
            rc, _ = run(self.ws.argv("batch", str(self.jobs)))
        self.assertEqual(rc, 0)


class DashboardCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)

    def test_snapshot_is_written_and_optionally_opened(self) -> None:
        state_dir = self.ws.base / "snapshot-state"
        with mock.patch.object(cli.webbrowser, "open") as opened:
            rc, _cap = run(["--config", str(self.ws.conf), "--state-dir", str(state_dir), "dashboard", "--open"])
        self.assertEqual(rc, 0)
        self.assertTrue((state_dir / "dashboard.html").is_file())
        opened.assert_called_once()

    def test_serve_runs_until_interrupted(self) -> None:
        fake = mock.Mock()
        fake.dashboard_token = "test-dashboard-token"
        expected_url = "http://127.0.0.1:9999/?token=test-dashboard-token"
        browser = cli.webbrowser.GenericBrowser("example-browser")
        pages = []

        def check_launch() -> None:
            argv = popen.call_args.args[0]
            self.assertEqual(argv[0], "example-browser")
            self.assertNotIn(fake.dashboard_token, repr(popen.call_args))
            uri = urlsplit(argv[1])
            self.assertEqual(uri.scheme, "file")
            page = Path(url2pathname(uri.path))
            pages.append(page)
            self.assertIn(f'content="0;url={expected_url}"', page.read_text(encoding="utf-8"))
            if os.name == "posix":
                self.assertEqual(page.stat().st_mode & 0o077, 0)
                self.assertEqual(page.parent.stat().st_mode & 0o077, 0)
            raise KeyboardInterrupt

        fake.serve_forever.side_effect = check_launch
        with (
            mock.patch.object(dashboard, "serve", return_value=fake) as serve,
            mock.patch.object(cli.webbrowser, "open", browser.open),
            mock.patch.object(cli.subprocess, "Popen") as popen,
        ):
            popen.return_value.wait.return_value = 0
            rc, cap = run(self.ws.argv("dashboard", "--serve", "--port", "9999", "--open"))
        self.assertEqual(rc, 0)
        # The browser already has the token; the terminal shows only the address.
        self.assertNotIn(fake.dashboard_token, cap.text + cap.errtext)
        self.assertIn("Dashboard running at http://127.0.0.1:9999/ (loopback only)", cap.text)
        self.assertIn("Opened it in your browser", cap.text)
        self.assertEqual(serve.call_args.args[3], 9999)
        self.assertFalse(pages[0].parent.exists())
        fake.server_close.assert_called_once()

    def test_serve_prints_the_token_url_when_no_browser_opens(self) -> None:
        """On a machine without a browser, the printed URL is the only way in."""
        fake = mock.Mock()
        fake.dashboard_token = "test-dashboard-token"
        fake.serve_forever.side_effect = KeyboardInterrupt
        with (
            mock.patch.object(dashboard, "serve", return_value=fake),
            mock.patch.object(cli.webbrowser, "open", return_value=False),
        ):
            rc, cap = run(self.ws.argv("dashboard", "--serve", "--port", "9995", "--open"))
        self.assertEqual(rc, 0)
        self.assertIn("Could not open a browser", cap.text)
        self.assertIn("http://127.0.0.1:9995/?token=test-dashboard-token", cap.text)
        self.assertNotIn("Opened it in your browser", cap.text)

    def test_serve_without_open_prints_the_token_url_as_a_secret(self) -> None:
        fake = mock.Mock()
        fake.dashboard_token = "test-dashboard-token"
        fake.serve_forever.side_effect = KeyboardInterrupt
        with mock.patch.object(dashboard, "serve", return_value=fake), mock.patch.object(cli.webbrowser, "open") as op:
            rc, cap = run(self.ws.argv("dashboard", "--serve", "--port", "9996"))
        self.assertEqual(rc, 0)
        op.assert_not_called()
        self.assertIn("http://127.0.0.1:9996/?token=test-dashboard-token", cap.text)
        self.assertIn("Keep this URL secret", cap.text)
        self.assertNotIn("Opened it in your browser", cap.text)

    def test_serve_passes_the_launch_command_and_context(self) -> None:
        fake = mock.Mock()
        fake.serve_forever.side_effect = KeyboardInterrupt
        with mock.patch.object(dashboard, "serve", return_value=fake) as serve:
            run(self.ws.argv("--docker-context", "ctx", "dashboard", "--serve", "--port", "9998"))
        prefix = serve.call_args.kwargs["command_prefix"]
        self.assertIn("--docker-context", prefix)
        self.assertEqual(serve.call_args.kwargs["docker_context"], "ctx")
        self.assertIs(serve.call_args.kwargs["settings_loaded"], True)

    def test_serve_marks_a_docker_context_flag_as_an_override(self) -> None:
        fake = mock.Mock()
        fake.serve_forever.side_effect = KeyboardInterrupt
        with (
            mock.patch.dict(os.environ),
            mock.patch.object(dashboard, "serve", return_value=fake) as serve,
        ):
            os.environ.pop("FLUFFLE_DOCKER_CONTEXT", None)
            run(self.ws.argv("--docker-context", "ctx", "dashboard", "--serve", "--port", "9997"))
        self.assertIs(serve.call_args.kwargs["docker_context_override"], True)

    def test_serve_marks_a_docker_context_environment_variable_as_an_override(self) -> None:
        fake = mock.Mock()
        fake.serve_forever.side_effect = KeyboardInterrupt
        with (
            mock.patch.dict(os.environ, {"FLUFFLE_DOCKER_CONTEXT": "env"}),
            mock.patch.object(dashboard, "serve", return_value=fake) as serve,
        ):
            run(self.ws.argv("dashboard", "--serve", "--port", "9996"))
        self.assertIs(serve.call_args.kwargs["docker_context_override"], True)

    def test_serve_does_not_mark_the_profile_context_as_an_override(self) -> None:
        fake = mock.Mock()
        fake.serve_forever.side_effect = KeyboardInterrupt
        with (
            mock.patch.dict(os.environ),
            mock.patch.object(dashboard, "serve", return_value=fake) as serve,
        ):
            os.environ.pop("FLUFFLE_DOCKER_CONTEXT", None)
            run(self.ws.argv("dashboard", "--serve", "--port", "9995"))
        self.assertIs(serve.call_args.kwargs["docker_context_override"], False)

    def test_serve_marks_a_dashboard_that_started_without_a_context_for_its_workers(self) -> None:
        fake = mock.Mock()
        fake.serve_forever.side_effect = KeyboardInterrupt
        with (
            mock.patch.dict(os.environ),
            mock.patch.object(dashboard, "serve", return_value=fake) as serve,
        ):
            os.environ.pop("FLUFFLE_DOCKER_CONTEXT", None)
            run(self.ws.argv("dashboard", "--serve", "--port", "9994"))
        self.assertIn("--started-without-context", serve.call_args.kwargs["command_prefix"])

    def test_worker_refuses_a_context_record_added_after_its_dashboard_started(self) -> None:
        self.ws.append_settings("context other\n")
        with mock.patch.object(docker, "active_context") as active:
            rc, cap = run(
                self.ws.argv(
                    "--started-without-context",
                    "request",
                    "start",
                    "projects/app",
                    "--profile",
                    "team-a",
                    "--base",
                    "HEAD",
                )
            )
        self.assertEqual(rc, cli.EXIT_USAGE)
        self.assertIn("the Docker context changed in the settings file", cap.errtext)
        active.assert_not_called()

    def test_worker_keeps_the_active_context_default_while_the_record_is_unchanged(self) -> None:
        rc, _cap = run(self.ws.argv("--started-without-context", "request", "list"))
        self.assertEqual(rc, 0)


class ReviewLifecycleTests(unittest.TestCase):
    """stop, logs and the front page."""

    def setUp(self) -> None:
        self.ws = Workspace(self)

    def running(self, request_id: str, **extra) -> None:
        info = {
            "profile": "team-a",
            "repository": "projects/app",
            "branch": "main",
            "started_at_utc": utc_iso(),
            "pid": os.getpid(),
            "request_id": request_id,
        }
        info.update(extra)
        self.ws.state.mark_running(request_id, info)

    def test_stop_unknown_review(self) -> None:
        rc, cap = run(self.ws.argv("stop", "20261201T120000Z-1-1"))
        self.assertEqual(rc, 1)
        self.assertIn("is in progress", cap.text)
        self.assertIn("fluffle runs", cap.text)

    def test_grouped_stop_uses_saved_target_when_current_context_is_unreadable(self) -> None:
        repo = self.ws.root / "projects/app"
        git(repo, "init", "--template=")
        git(repo, "config", "user.email", "alice@example.com")
        git(repo, "config", "user.name", "alice-example")
        git(repo, "config", "core.hooksPath", str(self.ws.base / "disabled-hooks"))
        git(repo, "commit", "--allow-empty", "-qm", "base")
        store = RequestStore(self.ws.state)
        request, (running, pending) = store.create_with_runs(
            repo, "projects/app", base="HEAD", profiles=["team-a", "team-b"]
        )
        active_id = running["id"]
        target = docker.DockerTarget(self.ws.base / "saved-docker", "original")
        store.update_run(
            request["id"],
            active_id,
            status="running",
            docker_context=target.context,
            docker_config_dir=str(target.config_dir),
            docker_daemon_id="recorded",
        )
        args = self.ws.argv("--docker-context", "changed")
        with (
            mock.patch.object(docker, "active_context", side_effect=docker.DockerError("context unreadable")) as active,
            mock.patch.object(
                docker, "daemon_id", side_effect=[OSError("unreadable"), "recorded", "recorded"]
            ) as daemon,
            mock.patch.object(docker, "stop_container", side_effect=[False, True]) as stop,
        ):
            rc, cap = run([*args, "request", "stop", request["id"], active_id])
            self.assertEqual(rc, 0)
            self.assertEqual(
                json.loads(cap.text),
                {active_id: {"stop_requested": True, "docker_confirmed": False, "status": "running"}},
            )
            stop.assert_not_called()
            self.assertTrue(self.ws.state.cancel_requested(active_id))
            rc, cap = run([*args, "stop", active_id])
            self.assertEqual(rc, 0)
            self.assertIn("Docker has not confirmed", cap.text)
            rc, cap = run([*args, "stop", active_id])
            self.assertEqual(rc, 0)
            self.assertIn("Docker confirmed the stop", cap.text)
            rc, cap = run([*args, "stop", pending["id"]])
            self.assertEqual(rc, 0)
            self.assertIn("attempt is stopped", cap.text)
            rc, cap = run([*args, "stop", pending["id"]])
            self.assertEqual(rc, 0)
            self.assertIn("Attempt status: stopped", cap.text)
        active.assert_not_called()
        self.assertEqual(daemon.call_args_list, [mock.call(target)] * 3)
        self.assertEqual(stop.call_args_list, [mock.call(target, f"fluffle-{active_id}")] * 2)
        self.assertEqual(store.runs(request["id"])[0]["status"], "running")

    def test_stop_of_a_local_review_does_not_wait_for_docker(self) -> None:
        outcome = {"stop_requested": True, "docker_confirmed": None, "status": "running"}
        with mock.patch.object(cli.grouped.GroupedReviews, "stop_run", return_value=outcome):
            rc, cap = run([*self.ws.argv(), "stop", "run-local"])
        self.assertEqual(rc, 0)
        self.assertIn("The local review is stopping", cap.text)

    def test_stop_running_container(self) -> None:
        rid = "20261201T120000Z-2-2"
        self.running(rid)
        with mock.patch.object(docker, "stop_container") as stop:
            rc, cap = run(self.ws.argv("stop", rid))
        self.assertEqual(rc, 0)
        stop.assert_called_once()
        self.assertIn("Check finished runs", cap.text)

    def test_stop_that_docker_does_not_confirm_is_not_reported_as_sent(self) -> None:
        rid = "20261201T120000Z-2-9"
        self.running(rid)
        with mock.patch.object(docker, "stop_container", return_value=False):
            rc, cap = run(self.ws.argv("stop", rid))
        self.assertEqual(rc, 1)
        self.assertNotIn("Stop sent", cap.text)
        self.assertIn("not confirmed", cap.text)

    def test_stop_queued_review_writes_a_cancel_marker_for_its_runner(self) -> None:
        rid = "20261201T120000Z-3-3"
        self.running(rid, status="waiting")
        rc, cap = run(self.ws.argv("stop", rid))
        self.assertEqual(rc, 0)
        self.assertTrue(self.ws.state.cancel_requested(rid))
        self.assertIn("Cancel requested", cap.text)

    def test_stop_rejects_a_bad_id(self) -> None:
        rc, _cap = run(self.ws.argv("stop", "../../etc"))
        self.assertEqual(rc, 1)

    def test_logs_bad_id(self) -> None:
        rc, _cap = run(self.ws.argv("logs", "bad id"))
        self.assertEqual(rc, 2)

    def test_logs_of_a_running_review_come_from_the_live_file(self) -> None:
        rid = "20261201T120000Z-5-5"
        self.running(rid)
        self.ws.state.running_log(rid).write_text("live line\n", encoding="utf-8")
        rc, cap = run(self.ws.argv("logs", rid))
        self.assertEqual(rc, 0)
        self.assertIn("live line", cap.text)

    def test_logs_of_a_running_review_without_a_file_use_docker_logs(self) -> None:
        rid = "20261201T120000Z-6-6"
        self.running(rid)
        with mock.patch.object(docker, "container_logs", return_value=b"from docker\n"):
            rc, cap = run(self.ws.argv("logs", rid))
        self.assertEqual(rc, 0)
        self.assertIn("from docker", cap.text)

    def test_logs_of_a_local_review_that_just_ended_do_not_use_docker(self) -> None:
        rid = "20261201T120000Z-9-9"
        self.ws.state.mark_running(rid, {"provider": "pr-agent"})
        self.ws.state.logs_dir().mkdir(parents=True, exist_ok=True)
        self.ws.state.retained_log(rid).write_bytes(b"kept\n")
        with mock.patch.object(docker, "container_logs", side_effect=AssertionError("asked Docker")):
            rc, cap = run(self.ws.argv("logs", rid))
        self.assertEqual((rc, cap.text), (0, "kept\n"))

    def test_logs_of_a_running_review_when_docker_has_nothing(self) -> None:
        rid = "20261201T120000Z-7-7"
        self.running(rid)
        with mock.patch.object(docker, "container_logs", return_value=None):
            rc, cap = run(self.ws.argv("logs", rid))
        self.assertEqual(rc, 1)
        self.assertIn("No output is stored", cap.text)

    def test_logs_of_a_finished_review_come_from_its_report(self) -> None:
        rid = "20261201T120000Z-8-8"
        report = self.ws.state.review_dir("team-a") / f"{rid}.txt"
        report.write_text("Review complete\nNo findings\n", encoding="utf-8")
        self.ws.state.append_run(
            {
                "request_id": rid,
                "started_at_utc": utc_iso(),
                "profile": "team-a",
                "repository": "projects/app",
                "branch": "main",
                "output_path": report.relative_to(self.ws.state.root).as_posix(),
                "exit_code": "0",
                "result": "success",
            }
        )
        self.ws.state.logs_dir().mkdir()
        self.ws.state.retained_log(rid).write_text("raw output", encoding="utf-8")
        with mock.patch.object(State, "read_runs", side_effect=AssertionError("loaded full history")):
            rc, cap = run(self.ws.argv("logs", rid))
        self.assertEqual(rc, 0)
        self.assertIn("No findings", cap.text)
        self.assertNotIn("raw output", cap.text)

    def test_logs_of_a_cancelled_review_without_a_report(self) -> None:
        rid = "cancelled"
        self.running(rid)
        self.ws.state.running_log(rid).write_bytes(b"cancelled\xff\n")
        self.ws.state.clear_running(rid)
        rc, cap = run(self.ws.argv("logs", rid))
        self.assertEqual(rc, 0)
        self.assertIn("cancelled\ufffd", cap.text)
        self.ws.state.append_run({"request_id": rid, "result": "cancelled", "output_path": "data/team-a/missing.txt"})
        rc, cap = run(self.ws.argv("logs", rid))
        self.assertEqual(rc, 0)
        self.assertIn("cancelled\ufffd", cap.text)

    def test_logs_rejects_retained_directory(self) -> None:
        self.ws.state.retained_log("folder").mkdir(parents=True)
        rc, _ = run(self.ws.argv("logs", "folder"))
        self.assertEqual(rc, 1)

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_logs_rejects_symlinked_log_and_log_folder(self) -> None:
        logs = self.ws.state.logs_dir()
        logs.mkdir()
        outside = self.ws.base / "outside.log"
        outside.write_text("private output", encoding="utf-8")
        self.ws.state.retained_log("alias").symlink_to(outside)
        rc, cap = run(self.ws.argv("logs", "alias"))
        self.assertEqual(rc, 1)
        self.assertNotIn("private output", cap.text)
        logs.rename(self.ws.state.root / "original")
        logs.symlink_to(self.ws.base, target_is_directory=True)
        rc, cap = run(self.ws.argv("logs", "outside"))
        self.assertEqual(rc, 1)
        self.assertNotIn("private output", cap.text)

    def test_logs_of_a_finished_review_without_output(self) -> None:
        rc, _cap = run(self.ws.argv("logs", "20261201T120000Z-9-9"))
        self.assertEqual(rc, 1)

    def test_logs_with_a_report_row_but_no_file(self) -> None:
        rid = "20261201T120000Z-10-10"
        self.ws.state.append_run(
            {
                "request_id": rid,
                "started_at_utc": utc_iso(),
                "profile": "team-a",
                "repository": "projects/app",
                "branch": "main",
                "output_path": "data/team-a/missing.txt",
                "exit_code": "1",
                "result": "failure",
            }
        )
        rc, _ = run(self.ws.argv("logs", rid))
        self.assertEqual(rc, 1)


class AddCommandTests(unittest.TestCase):
    """fluffle add in the first-run, already-onboarded and confirmation paths."""

    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.new_repo = self.ws.add_repo("projects/fresh")

    def test_first_run_creates_settings_next_to_the_repository_parent(self) -> None:
        home = self.ws.base / "home"
        home.mkdir()
        conf = home / "config.toml"
        with (
            mock.patch.object(onboard, "origin_slug", return_value=("alice-example", "fresh")),
            mock.patch.object(onboard, "gh_identity", return_value=onboard.GhIdentity(login="alice-example")),
            mock.patch.object(cli, "_logged_in", return_value=(True, None)),
        ):
            rc, cap = run(
                ["--config", str(conf), "--state-dir", str(self.ws.state_dir), "add", str(self.new_repo), "--yes"]
            )
        self.assertEqual(rc, 0)
        self.assertTrue(conf.is_file())
        self.assertIn("Created", cap.text)

    def test_first_run_prints_folder_names_that_look_like_markup_as_they_are(self) -> None:
        repo = self.ws.base / "[red]" / "fresh"
        (repo / ".git").mkdir(parents=True)
        conf = self.ws.base / "[bold]" / "config.toml"
        with (
            mock.patch.object(cli, "console", cli.Console(width=500, height=50, color_system=None)),
            mock.patch.object(cli, "_logged_in", return_value=(True, None)),
            mock.patch("builtins.input", return_value="y") as answer,
        ):
            rc, cap = run(
                ["--config", str(conf), "--state-dir", str(self.ws.state_dir), "add", str(repo), "--profile", "team-b"]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(answer.call_count, 2)
        (backup,) = (conf.parent / "backups").iterdir()
        self.assertIn(f"No settings yet. Create {conf} with root {repo.parent} and add", cap.text)
        self.assertIn(f"Created {conf} with root {repo.parent}.", cap.text)
        self.assertIn(f"Saved in {conf}.", cap.text)
        self.assertIn(f"The previous settings are in {backup}.", cap.text)

    def test_first_run_with_a_mistyped_path_writes_nothing(self) -> None:
        home = self.ws.base / "home-typo"
        home.mkdir()
        conf = home / "config.toml"
        rc, cap = run(
            ["--config", str(conf), "--state-dir", str(self.ws.state_dir), "add", str(self.ws.base / "appp"), "--yes"]
        )
        self.assertEqual(rc, 2)
        self.assertFalse(conf.exists())
        self.assertIn("No settings were written", cap.err.getvalue())

    def test_first_run_that_the_person_cancels_writes_nothing(self) -> None:
        home = self.ws.base / "home-cancel"
        home.mkdir()
        conf = home / "config.toml"
        with mock.patch.object(cli.Confirm, "ask", return_value=False):
            rc, cap = run(["--config", str(conf), "--state-dir", str(self.ws.state_dir), "add", str(self.new_repo)])
        self.assertEqual(rc, 0)
        self.assertFalse(conf.exists())
        self.assertIn("Cancelled", cap.text)

    def test_already_onboarded_repository_is_reported(self) -> None:
        rc, cap = run(self.ws.argv("add", str(self.ws.root / "projects/app")))
        self.assertEqual(rc, 0)
        self.assertIn("Already onboarded", cap.text)

    def test_yes_does_not_move_an_onboarded_repo_to_another_profile(self) -> None:
        before = self.ws.conf.read_text(encoding="utf-8")
        with mock.patch.object(cli, "_has_terminal", return_value=True):
            rc, cap = run(self.ws.argv("add", str(self.ws.root / "projects/app"), "--profile", "team-b", "--yes"))
        self.assertEqual(rc, 2)
        self.assertIn("already mapped", cap.errtext)
        self.assertEqual(self.ws.conf.read_text(encoding="utf-8"), before)

    def test_an_onboarded_repo_moves_after_the_person_agrees(self) -> None:
        for profile in ("team-b", "fresh-team"):  # an existing profile, then one this command creates
            with (
                self.subTest(profile=profile),
                mock.patch.object(cli, "_has_terminal", return_value=True),
                mock.patch.object(cli.Confirm, "ask", return_value=True) as ask,
                mock.patch.object(cli, "_logged_in", return_value=(True, None)),
            ):
                previous = self.ws.config().repos["projects/app"].profile
                rc, cap = run(self.ws.argv("add", str(self.ws.root / "projects/app"), "--profile", profile))
                self.assertEqual(rc, 0, cap.errtext)
                ask.assert_called_once()
                self.assertIn(f"from {previous} to {profile}?", ask.call_args.args[0])
                self.assertIs(ask.call_args.kwargs["default"], False)
                self.assertIn("Moved.", cap.text)
                self.assertEqual(self.ws.config().repos["projects/app"].profile, profile)
        self.assertEqual(len(list((self.ws.base / "backups").iterdir())), 2)

    def test_declining_a_move_changes_nothing_and_says_how_to_move_it(self) -> None:
        before = self.ws.conf.read_text(encoding="utf-8")
        for answer in ({"return_value": False}, {"side_effect": EOFError}):
            with (
                self.subTest(answer=answer),
                mock.patch.object(cli, "_has_terminal", return_value=True),
                mock.patch.object(cli.Confirm, "ask", **answer),
            ):
                rc, cap = run(self.ws.argv("add", str(self.ws.root / "projects/app"), "--profile", "team-b"))
            self.assertEqual(rc, 0)
            self.assertIn("Nothing changed. To move it, run `", cap.text)
            self.assertEqual(self.ws.conf.read_text(encoding="utf-8"), before)
        self.assertFalse((self.ws.base / "backups").exists())

    def test_the_move_hint_adds_a_missing_profile_first_and_its_commands_work(self) -> None:
        repo = str(self.ws.root / "projects/app")
        with mock.patch.object(cli, "_has_terminal", return_value=False):
            options = ["--state-dir", str(self.ws.state_dir), "--docker-context", "remote"]
            rc, cap = run(self.ws.argv(*options, "add", repo, "--profile", "fresh-team", "--limit", "9"))
        self.assertEqual(rc, 2)
        prefix = ["fluffle", "--config", str(self.ws.conf), *options]
        steps = (["profile", "add", "fresh-team", "--limit", "9"], ["map", repo, "fresh-team"])
        commands = [" ".join(_shell_quote(part) for part in [*prefix, *step]) for step in steps]
        self.assertIn(f"run `{commands[0]}`, then `{commands[1]}`.", cap.errtext)
        self.assertIn("profile add fresh-team --limit 9", cap.errtext)
        for step in steps:
            rc, cap = run([*prefix[1:], *step])
            self.assertEqual(rc, 0, cap.errtext)
        self.assertEqual(self.ws.config().repos["projects/app"].profile, "fresh-team")
        self.assertEqual(self.ws.config().profiles["fresh-team"].limit, 9)

    def test_the_move_hint_is_not_printed_for_a_profile_that_could_not_be_added(self) -> None:
        repo = str(self.ws.root / "projects/app")
        for profile, limit, message in (
            ("TEAM-B", "3", "only by case"),
            ("evidence", "3", "reserved"),
            ("bad name", "3", "invalid profile name"),
            ("fresh-team", "0", "positive integer"),
        ):
            with self.subTest(profile=profile), mock.patch.object(cli, "_has_terminal", return_value=False):
                rc, cap = run(self.ws.argv("add", repo, "--profile", profile, "--limit", limit))
            self.assertEqual(rc, 2)
            self.assertIn(message, cap.errtext)
            self.assertNotIn("profile add", cap.errtext)

    def test_a_closed_or_redirected_stdin_is_not_a_terminal(self) -> None:
        for stdin, expected in (
            (None, False),
            (io.StringIO(), False),
            (mock.Mock(isatty=mock.Mock(return_value=True)), True),
        ):
            with self.subTest(expected=expected), mock.patch.object(cli.sys, "stdin", stdin):
                self.assertIs(cli._has_terminal(), expected)

    def test_declining_leaves_the_file_unchanged(self) -> None:
        before = self.ws.conf.read_text(encoding="utf-8")
        with (
            mock.patch.object(onboard, "origin_slug", return_value=("team-a", "fresh")),
            mock.patch.object(onboard, "gh_identity", return_value=onboard.GhIdentity(login="team-a")),
            mock.patch.object(cli.Confirm, "ask", return_value=False),
        ):
            rc, cap = run(self.ws.argv("add", str(self.new_repo)))
        self.assertEqual(rc, 0)
        self.assertIn("Cancelled", cap.text)
        self.assertEqual(self.ws.conf.read_text(encoding="utf-8"), before)

    def test_onboarding_with_sign_in_offered_and_accepted(self) -> None:
        with (
            mock.patch.object(cli, "_logged_in", return_value=(False, None)),
            mock.patch.object(cli.Confirm, "ask", return_value=True),
            mock.patch.object(cli, "cmd_login", return_value=0) as login,
        ):
            rc, _ = run(self.ws.argv("add", str(self.new_repo), "--profile", "team-b"))
        self.assertEqual(rc, 0)
        login.assert_called_once()
        self.assertEqual(login.call_args.args[0].profile, "team-b")

    def test_onboarding_with_sign_in_declined_gives_the_command(self) -> None:
        with (
            mock.patch.object(cli, "_logged_in", return_value=(False, None)),
            mock.patch.object(cli.Confirm, "ask", side_effect=[True, False]),
        ):
            rc, cap = run(self.ws.argv("add", str(self.new_repo), "--profile", "team-b"))
        self.assertIn(review.format_command(["fluffle", *self.ws.argv(), "login", "--", "team-b"]), cap.text)
        self.assertEqual(rc, 0)

    def test_onboarding_with_yes_names_the_next_step_for_sign_in(self) -> None:
        with mock.patch.object(cli, "_logged_in", return_value=(False, None)):
            args = ["--docker-context", "test-context", "add", str(self.new_repo), "--profile", "team-b", "--yes"]
            _rc, cap = run(self.ws.argv(*args))
        expected = review.format_command(["fluffle", *self.ws.argv(), *args[:2], "login", "--", "team-b"])
        self.assertIn(expected, cap.text)

    def test_docker_failure_during_the_sign_in_check_is_not_fatal(self) -> None:
        with mock.patch.object(cli, "_logged_in", side_effect=docker.DockerError("no docker")):
            rc, cap = run(self.ws.argv("add", str(self.new_repo), "--profile", "team-b", "--yes"))
        self.assertEqual(rc, 0)
        self.assertIn("Could not check the sign-in", cap.text)

    def test_repo_outside_the_root_is_refused(self) -> None:
        outside = self.ws.base / "elsewhere" / "app"
        (outside / ".git").mkdir(parents=True)
        rc, cap = run(self.ws.argv("add", str(outside), "--profile", "team-a", "--yes"))
        self.assertEqual(rc, 2)
        self.assertIn("outside the root", cap.errtext)
        self.assertIn(f"`{settings_command(self.ws.conf, 'root set FOLDER')}`", cap.errtext)

    def test_missing_origin_needs_a_profile(self) -> None:
        with mock.patch.object(onboard, "origin_slug", return_value=None):
            rc, cap = run(self.ws.argv("add", str(self.new_repo), "--yes"))
        self.assertEqual(rc, 2)
        self.assertIn("no GitHub 'origin'", cap.errtext)

    def test_an_origin_on_another_host_needs_a_profile(self) -> None:
        def refused(origin: onboard.OtherOrigin, *options: str) -> str:
            with (
                mock.patch.object(onboard, "origin_slug", return_value=None),
                mock.patch.object(onboard, "other_origin", return_value=origin),
                mock.patch.object(onboard, "gh_identity", side_effect=AssertionError("GitHub is not involved")),
            ):
                rc, cap = run(self.ws.argv("add", str(self.new_repo), "--yes", *options))
            self.assertEqual(rc, 2)
            self.assertEqual(self.ws.conf.read_text(encoding="utf-8"), before)
            return cap.errtext

        before = self.ws.conf.read_text(encoding="utf-8")
        text = refused(onboard.OtherOrigin("on GitLab, owned by 'team-a'", "team-a"))
        self.assertIn("'origin' is on GitLab, owned by 'team-a'", text)
        self.assertIn("--profile team-a`", text)  # a profile of that name exists, so it is suggested
        self.assertIn("Profiles you have: team-a", text)
        self.assertIn("--profile NAME`", refused(onboard.OtherOrigin("on GitLab, owned by 'other'", "other")))
        elsewhere = onboard.OtherOrigin("on git.example.com", None)
        self.assertIn("--profile NAME`", refused(elsewhere))
        # A target asked for a new profile is kept; an existing profile keeps its own.
        self.assertIn("--profile NAME --limit 8`", refused(elsewhere, "--limit", "8"))
        self.assertIn("--profile team-a`", refused(onboard.OtherOrigin("on GitLab", "team-a"), "--limit", "8"))
        self.assertNotIn("--profile", refused(elsewhere, "--limit", "0"))
        self.ws.conf.write_text(before.split("[profiles")[0], encoding="utf-8")
        before = self.ws.conf.read_text(encoding="utf-8")
        self.assertIn("A new name creates a profile", refused(onboard.OtherOrigin("on git.example.com", None)))

    def test_gh_not_signed_in_needs_a_profile(self) -> None:
        with (
            mock.patch.object(onboard, "origin_slug", return_value=("team-a", "fresh")),
            mock.patch.object(onboard, "gh_identity", side_effect=onboard.GhError("gh is not signed in")),
        ):
            rc, cap = run(self.ws.argv("add", str(self.new_repo), "--yes"))
        self.assertEqual(rc, 2)
        self.assertIn("gh is not signed in", cap.errtext)

    def test_unrelated_owner_needs_a_profile(self) -> None:
        with (
            mock.patch.object(onboard, "origin_slug", return_value=("stranger", "fresh")),
            mock.patch.object(onboard, "gh_identity", return_value=onboard.GhIdentity(login="team-a")),
        ):
            rc, cap = run(self.ws.argv("add", str(self.new_repo), "--yes"))
        self.assertEqual(rc, 2)
        self.assertIn("neither your GitHub account", cap.errtext)

    def test_existing_profile_keeps_its_limit(self) -> None:
        with mock.patch.object(cli, "_logged_in", return_value=(True, None)):
            rc, cap = run(self.ws.argv("add", str(self.new_repo), "--profile", "team-a", "--limit", "9", "--yes"))
        self.assertEqual(rc, 0)
        self.assertIn("existing profile", cap.text)

    def test_a_new_profile_that_only_differs_by_case_is_refused(self) -> None:
        before = self.ws.conf.read_text(encoding="utf-8")
        with mock.patch.object(cli, "_logged_in", return_value=(True, None)):
            rc, cap = run(self.ws.argv("add", str(self.new_repo), "--profile", "TEAM-A", "--yes"))
        self.assertEqual(rc, 2)
        self.assertRegex(cap.errtext, "'TEAM-A' differs from 'team-a' only by case")
        self.assertEqual(self.ws.conf.read_text(encoding="utf-8"), before)

    def test_a_different_profile_for_a_mapped_repo_is_refused_without_a_terminal(self) -> None:
        before = self.ws.conf.read_text(encoding="utf-8")
        with (
            mock.patch.object(cli, "_has_terminal", return_value=False),
            mock.patch.object(cli.Confirm, "ask", return_value=True) as confirm,
            mock.patch.object(onboard, "origin_slug") as origin,
        ):
            rc, cap = run(self.ws.argv("add", str(self.ws.root / "projects/app"), "--profile", "team-b"))
        self.assertEqual(rc, 2)
        self.assertIn("'projects/app' is already mapped to profile 'team-a'", cap.errtext)
        confirm.assert_not_called()
        origin.assert_not_called()
        self.assertNotIn("Review checks", cap.text)
        self.assertEqual(self.ws.conf.read_text(encoding="utf-8"), before)
        self.assertFalse((self.ws.base / "backups").exists())

    def test_add_reports_a_mapping_that_another_command_saved_first(self) -> None:
        real_add_mapping = onboard.add_mapping

        def saved_by_another_command(*args, **kwargs):
            real_add_mapping(*args, **kwargs)
            return real_add_mapping(*args, **kwargs)

        with (
            mock.patch.object(onboard, "add_mapping", side_effect=saved_by_another_command),
            mock.patch.object(cli, "_logged_in", return_value=(True, None)),
        ):
            rc, cap = run(self.ws.argv("add", str(self.new_repo), "--profile", "team-b", "--yes"))
        self.assertEqual(rc, 0)
        self.assertIn("Already onboarded", cap.text)
        self.assertNotIn("None", cap.text)

    def test_add_names_the_settings_file_and_the_backup_of_the_previous_settings(self) -> None:
        before = self.ws.conf.read_text(encoding="utf-8")
        with (
            mock.patch.object(cli, "console", cli.Console(width=500, color_system=None)),
            mock.patch.object(cli, "_logged_in", return_value=(True, None)),
        ):
            rc, cap = run(self.ws.argv("add", str(self.new_repo), "--profile", "team-b", "--yes"))
        self.assertEqual(rc, 0)
        (backup,) = (self.ws.base / "backups").iterdir()
        self.assertRegex(backup.name, r"^config\.\d{8}T\d{6}Z\.toml$")
        self.assertEqual(backup.read_text(encoding="utf-8"), before)
        self.assertIn(f"Saved in {self.ws.conf}.", cap.text)
        self.assertIn(f"The previous settings are in {backup}.", cap.text)
        self.assertIn("CodeRabbit only (add offline checks in reviewers.toml)", cap.text)
        self.assertEqual(self.ws.config().repos["projects/fresh"].profile, "team-b")
        self.assertFalse(self.ws.conf.with_name("config.toml.bak").exists())

    def test_add_help_says_the_default_profile_is_the_github_owner(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit) as exc:
            cli.main(["add", "--help"])
        self.assertEqual(exc.exception.code, 0)
        text = " ".join(output.getvalue().split())
        self.assertIn("default: the repository's GitHub owner", text)


class SettingsCommandTests(unittest.TestCase):
    """map, unmap, profile and root, each writing the settings file through the shared backup path."""

    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.enterContext(contextlib.chdir(self.ws.base))
        self.enterContext(mock.patch.object(cli, "console", cli.Console(width=500, color_system=None)))
        self.before = self.ws.conf.read_text(encoding="utf-8")

    def backups(self) -> list[str]:
        folder = self.ws.base / "backups"
        return [path.read_text(encoding="utf-8") for path in folder.iterdir()] if folder.is_dir() else []

    def assert_saved(self, *args: str) -> str:
        """Run a command that changes the settings, and check that it kept and named the previous version."""
        rc, cap = run(self.ws.argv(*args))
        self.assertEqual(rc, 0, cap.errtext)
        self.assertEqual(self.backups(), [self.before])
        self.assertIn(f"Saved in {self.ws.conf}.", cap.text)
        self.assertIn(f"The previous settings are in {self.ws.base / 'backups'}.", cap.text)
        return cap.text

    def assert_unchanged(self, *args: str, rc: int) -> str:
        code, cap = run(self.ws.argv(*args))
        self.assertEqual(code, rc, cap.text + cap.errtext)
        self.assertEqual(self.ws.conf.read_text(encoding="utf-8"), self.before)
        self.assertEqual(self.backups(), [])
        return cap.text + cap.errtext

    def test_map_adds_a_mapping(self) -> None:
        self.ws.add_repo("projects/fresh")
        self.assertIn("Mapped projects/fresh to team-b. ", self.assert_saved("map", "projects/fresh", "team-b"))
        self.assertEqual(self.ws.config().repos["projects/fresh"].profile, "team-b")

    def test_map_moves_a_mapping(self) -> None:
        self.assertIn("Mapped projects/app to team-b (was team-a).", self.assert_saved("map", "projects/app", "team-b"))
        self.assertEqual({rel: row.profile for rel, row in self.ws.config().repos.items()}, {"projects/app": "team-b"})

    def test_map_reports_the_key_it_saved_when_root_moved_up_meanwhile(self) -> None:
        self.ws.add_repo("projects/fresh")
        settings = onboard.load_document(self.before)
        settings["root"] = str(self.ws.root / "projects")
        for table in settings["profiles"].values():
            table["repos"] = []
        self.ws.conf.write_text(onboard.render_settings(settings), encoding="utf-8")
        real_set_mapping = onboard.set_mapping

        def after_root_moved_up(*args, **kwargs):
            self.ws.conf.write_text(self.before, encoding="utf-8")
            return real_set_mapping(*args, **kwargs)

        with mock.patch.object(onboard, "set_mapping", side_effect=after_root_moved_up):
            text = self.assert_saved("map", str(self.ws.root / "projects/fresh"), "team-b")
        self.assertIn("Mapped projects/fresh to team-b.", text)

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_map_refuses_a_folder_that_became_a_link_to_another_checkout(self) -> None:
        folder = self.ws.add_repo("projects/fresh")
        other = self.ws.add_repo("projects/other")
        real_set_mapping = onboard.set_mapping

        def after_the_folder_was_replaced(*args, **kwargs):
            shutil.rmtree(folder)
            folder.symlink_to(other)
            return real_set_mapping(*args, **kwargs)

        with mock.patch.object(onboard, "set_mapping", side_effect=after_the_folder_was_replaced):
            self.assertIn("The checkout changed.", self.assert_unchanged("map", "projects/fresh", "team-b", rc=2))

    def test_map_to_the_same_profile_changes_nothing(self) -> None:
        self.assertIn("already uses profile team-a", self.assert_unchanged("map", "projects/app", "team-a", rc=0))

    def test_another_spelling_of_a_mapped_folder_is_the_same_repository(self) -> None:
        # Only projects/app is on disk; a disk that ignores case answers for both spellings.
        with mock.patch.object(onboard.os.path, "samefile", return_value=True):
            text = self.assert_unchanged("add", "projects/APP", "--profile", "team-b", "--yes", rc=2)
            self.assertIn("'projects/app' is already mapped to profile 'team-a'", text)
            text = self.assert_saved("map", "projects/APP", "team-b")
        self.assertIn("Mapped projects/app to team-b (was team-a).", text)
        self.assertEqual({rel: row.profile for rel, row in self.ws.config().repos.items()}, {"projects/app": "team-b"})

    def test_every_command_accepts_another_spelling_and_saves_the_one_on_disk(self) -> None:
        self.ws.add_repo("projects/fresh")
        # Only projects/app and projects/fresh are on disk; a disk that ignores case answers for both spellings.
        with mock.patch.object(onboard.os.path, "samefile", return_value=True):
            self.assertEqual(review.select_repo(self.ws.config(), "projects/APP").profile, "team-a")
            self.assertIn("Mapped projects/fresh to team-b.", self.assert_saved("map", "projects/FRESH", "team-b"))
            self.assertEqual(review.select_repo(self.ws.config(), "projects/Fresh").rel, "projects/fresh")
            rc, cap = run(self.ws.argv("unmap", "projects/FRESH"))
        self.assertEqual(rc, 0, cap.errtext)
        self.assertIn("Unmapped projects/fresh (was team-b).", cap.text)

    def test_a_mapping_saved_with_another_spelling_keeps_working(self) -> None:
        self.ws.write_settings(self.ws.lines.replace("repo projects/app team-a", "repo projects/APP team-a"))
        config = self.ws.config()
        with mock.patch.object(onboard.os.path, "samefile", return_value=True):
            for spelling in ("projects/app", "projects/APP"):
                selection = review.select_repo(config, spelling)
                self.assertEqual((selection.rel, selection.profile), ("projects/APP", "team-a"))
            updated = onboard.set_mapping(
                self.ws.conf, "projects/app", "team-b", "team-a", expected_repository="projects/APP"
            )
        self.assertEqual({rel: row.profile for rel, row in updated.repos.items()}, {"projects/APP": "team-b"})
        # A resolved path has the name on disk on Windows and the name in the settings on macOS. Both are this checkout.
        real = os.path.realpath
        with mock.patch.object(onboard.os.path, "samefile", return_value=True):
            for name in ("app", "APP"):
                resolved = str(self.ws.root / "projects" / name)
                with mock.patch.object(
                    onboard.os.path,
                    "realpath",
                    side_effect=lambda path, *args, resolved=resolved, **kwargs: (
                        resolved if str(path).endswith("APP") else real(path, *args, **kwargs)
                    ),
                ):
                    self.assertTrue(onboard._resolves(self.ws.root, "projects/APP"))

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_unmap_prefers_another_spelling_of_a_link_over_its_target(self) -> None:
        (self.ws.root / "projects/link").symlink_to(self.ws.root / "projects/app")
        self.ws.write_settings(self.ws.lines + "repo projects/LINK team-b\n")
        with mock.patch.object(onboard.os.path, "samefile", return_value=True):
            rc, cap = run(self.ws.argv("unmap", "projects/link"))
        self.assertEqual(rc, 0, cap.errtext)
        self.assertIn("Unmapped projects/LINK (was team-b).", cap.text)
        self.assertEqual(list(self.ws.config().repos), ["projects/app"])

    def test_two_folders_that_differ_only_by_case_stay_two_repositories(self) -> None:
        config = self.ws.config()
        with mock.patch.object(onboard.os.path, "samefile", return_value=False):
            self.assertEqual(onboard.mapped_key(config, "projects/APP"), "projects/APP")
        with mock.patch.object(onboard.os.path, "samefile", side_effect=FileNotFoundError):
            self.assertEqual(onboard.mapped_key(config, "projects/APP"), "projects/APP")
        self.assertEqual(onboard.mapped_key(config, "projects/other"), "projects/other")
        # Two entries stay two repositories even when one is a link to the other, so both are the same file.
        with (
            mock.patch.object(onboard.os.path, "samefile", return_value=True),
            mock.patch.object(onboard.os, "listdir", return_value=["projects", "app", "APP"]),
        ):
            self.assertEqual(onboard.mapped_key(config, "projects/APP"), "projects/APP")

    def test_windows_folders_that_differ_only_by_case_stay_two_repositories(self) -> None:
        config = self.ws.config()
        with mock.patch(
            "fluffle.config.spelled_on_disk", side_effect=lambda path, root: PureWindowsPath("C:/code") / path.name
        ):
            self.assertEqual(onboard.mapped_key(config, "projects/APP"), "projects/APP")
            for name, same in (("app", True), ("APP", False)):
                checkout = PureWindowsPath("C:/code") / name
                self.assertIs(onboard.names_checkout(config.root, "projects/app", checkout), same)

    def test_another_spelling_is_found_when_the_parent_folder_cannot_be_listed(self) -> None:
        config = self.ws.config()
        app = os.lstat(self.ws.root / "projects/app")
        other = os.lstat(self.ws.add_repo("projects/other"))
        real_lstat = os.lstat

        def lookup(found: object):
            """A disk where projects/APP answers with this entry, or is missing."""

            def lstat(path, *args, **kwargs):
                if Path(path).name != "APP":
                    return real_lstat(path, *args, **kwargs)
                if isinstance(found, OSError):
                    raise found
                return found

            return mock.patch.object(onboard.os, "lstat", side_effect=lstat)

        hidden = mock.patch.object(onboard.os, "listdir", side_effect=PermissionError)
        with hidden, lookup(app):
            self.assertEqual(onboard.mapped_key(config, "projects/APP"), "projects/app")
            self.assertTrue(onboard.names_checkout(config.root, "projects/APP", config.root / "projects/app"))
        # A link and its target, or a folder that is gone, stay apart.
        for found in (other, FileNotFoundError()):
            with self.subTest(found=found), hidden, lookup(found):
                self.assertEqual(onboard.mapped_key(config, "projects/APP"), "projects/APP")
        with hidden, lookup(app):
            self.assertFalse(onboard.names_checkout(config.root, "projects/APP", config.root / "projects/other"))

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "needs a folder this user can enter but not list")
    def test_a_checkout_in_a_folder_that_cannot_be_listed_keeps_its_mapping(self) -> None:
        parent = self.ws.root / "projects"
        parent.chmod(0o300)
        self.addCleanup(parent.chmod, 0o700)
        self.assertEqual(review.select_repo(self.ws.config(), "projects/app").profile, "team-a")
        twin = parent / "APP"
        expected = "projects/app" if twin.exists() else "projects/APP"  # does this disk ignore case?
        self.assertEqual(onboard.mapped_key(self.ws.config(), "projects/APP"), expected)

    def test_a_home_folder_that_does_not_exist_is_a_settings_error(self) -> None:
        with mock.patch.object(onboard, "repository_path", side_effect=RuntimeError("no home folder")):
            for args in (("map", "~nobody/x", "team-b"), ("unmap", "~nobody/x")):
                self.assertIn("cannot resolve ~nobody/x: no home folder", self.assert_unchanged(*args, rc=2))

    def test_map_refuses_an_unknown_profile_and_a_missing_checkout(self) -> None:
        text = self.assert_unchanged("map", "projects/app", "nobody", rc=2)
        self.assertIn("Unknown profile 'nobody'", text)
        self.assertIn(f"`{settings_command(self.ws.conf, 'profile add nobody')}`", text)
        self.assertIn("not a folder", self.assert_unchanged("map", "projects/none", "team-b", rc=2))
        # Only a command that can work is suggested.
        text = self.assert_unchanged("map", "projects/app", "TEAM-B", rc=2)
        self.assertIn("Use 'team-b', which differs only by case.", text)

    def test_unmap_removes_the_mapping_and_keeps_the_profile(self) -> None:
        self.assertIn("Unmapped projects/app (was team-a).", self.assert_saved("unmap", "projects/app"))
        config = self.ws.config()
        self.assertEqual(config.repos, {})
        self.assertIn("team-a", config.profiles)
        self.assertTrue((self.ws.root / "projects/app/.git").is_dir())

    def test_unmap_names_the_profile_the_repository_had_when_it_was_saved(self) -> None:
        real_remove_mapping = onboard.remove_mapping

        def moved_by_another_command(*args, **kwargs):
            # Another command moves the repository after this one loaded the settings and before it takes the lock.
            onboard.set_mapping(self.ws.conf, str(self.ws.root / "projects/app"), "team-b", "team-a")
            self.before = self.ws.conf.read_text(encoding="utf-8")
            shutil.rmtree(self.ws.base / "backups")
            return real_remove_mapping(*args, **kwargs)

        with mock.patch.object(onboard, "remove_mapping", side_effect=moved_by_another_command):
            self.assertIn("Unmapped projects/app (was team-b).", self.assert_saved("unmap", "projects/app"))

    def test_unmap_works_after_the_checkout_was_deleted(self) -> None:
        shutil.rmtree(self.ws.root / "projects/app")
        self.assert_saved("unmap", str(self.ws.root / "projects/app"))
        self.assertEqual(self.ws.config().repos, {})

    def test_unmap_of_a_deleted_checkout_here_leaves_the_same_name_under_root(self) -> None:
        self.ws.add_repo("app")
        self.assert_saved("map", "app", "team-b")
        shutil.rmtree(self.ws.root / "projects/app")
        with contextlib.chdir(self.ws.root / "projects"):
            rc, cap = run(self.ws.argv("unmap", "app"))
        self.assertEqual(rc, 0, cap.errtext)
        self.assertIn("Unmapped projects/app (was team-a).", cap.text)
        self.assertEqual(list(self.ws.config().repos), ["app"])

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_unmap_finds_a_mapping_listed_by_a_symlink_name(self) -> None:
        (self.ws.root / "alias").symlink_to(self.ws.root / "projects/app")
        self.ws.write_settings(self.ws.lines.replace("repo projects/app team-a", "repo alias team-b"))
        self.before = self.ws.conf.read_text(encoding="utf-8")
        self.assertIn("Unmapped alias (was team-b).", self.assert_saved("unmap", "alias"))

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_unmap_prefers_the_mapping_of_the_symlink_that_was_named(self) -> None:
        (self.ws.root / "alias").symlink_to(self.ws.root / "projects/app")
        self.ws.append_settings("repo alias team-b\n")
        self.before = self.ws.conf.read_text(encoding="utf-8")
        self.assertIn("Unmapped alias (was team-b).", self.assert_saved("unmap", "alias"))
        self.assertEqual(list(self.ws.config().repos), ["projects/app"])

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_unmap_keeps_the_name_typed_through_a_symlinked_root(self) -> None:
        (self.ws.root / "alias").symlink_to(self.ws.root / "projects/app")
        (self.ws.base / "link").symlink_to(self.ws.root)
        self.ws.append_settings("repo alias team-b\n")
        self.before = self.ws.conf.read_text(encoding="utf-8")
        self.assertIn("Unmapped alias (was team-b).", self.assert_saved("unmap", str(self.ws.base / "link/alias")))
        self.assertEqual(list(self.ws.config().repos), ["projects/app"])

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_unmap_follows_a_symlink_before_its_parent(self) -> None:
        self.ws.add_repo("app")
        self.ws.add_repo("nested/app")
        (self.ws.root / "nested/deep").mkdir()
        (self.ws.root / "alias").symlink_to(self.ws.root / "nested/deep")
        self.ws.append_settings("repo app team-b\nrepo nested/app team-b\n")
        self.before = self.ws.conf.read_text(encoding="utf-8")
        named = f"{self.ws.root}/alias/../app"
        self.assertTrue(Path(named).samefile(self.ws.root / "nested/app"))
        self.assertIn("Unmapped nested/app (was team-b).", self.assert_saved("unmap", named))
        self.assertIn("app", self.ws.config().repos)

    def test_the_sign_in_command_keeps_a_path_that_a_shell_would_expand(self) -> None:
        config = dataclasses.replace(self.ws.config(), config_file=Path("/tmp/a$b/config.toml"))
        quoted = "'/tmp/a$b/config.toml'" if os.name == "posix" else "'\\tmp\\a$b\\config.toml'"
        self.assertIn(quoted, cli._login_command(config, State(self.ws.state_dir), None, "team-a").plain)

    def test_unmap_uses_the_shared_path_lookup_and_refuses_what_is_not_mapped(self) -> None:
        self.assertIn("is not mapped", self.assert_unchanged("unmap", "projects/other", rc=2))
        # The same relative path exists here, outside the root, so it names that folder and not the mapping.
        self.ws.add_repo("../projects/app")
        self.assertIn("is not mapped", self.assert_unchanged("unmap", "projects/app", rc=2))

    def test_profile_add_uses_the_default_or_given_limit_and_names_the_sign_in_command(self) -> None:
        text = self.assert_saved("profile", "add", "team-c")
        self.assertIn("Added profile team-c with 3 reviews per hour.", text)
        command = ["fluffle", *self.ws.argv("login", "--", "team-c")]
        self.assertIn(" ".join(_shell_quote(part) for part in command), text)
        self.assertEqual(self.ws.config().profiles["team-c"].limit, 3)
        self.assertEqual(run(self.ws.argv("profile", "add", "team-d", "--limit", "7"))[0], 0)
        self.assertEqual(self.ws.config().profiles["team-d"].limit, 7)

    def test_profile_add_refuses_a_duplicate_a_case_twin_and_a_bad_limit(self) -> None:
        for args, message in (
            (("team-a",), "already exists"),
            (("TEAM-A",), "only by case. Choose another name for the new profile."),
            (("evidence",), "reserved"),
            (("team-c", "--limit", "0"), "positive integer"),
        ):
            with self.subTest(args=args):
                self.assertIn(message, self.assert_unchanged("profile", "add", *args, rc=2))

    def test_profile_set_limit_changes_only_that_profile(self) -> None:
        text = self.assert_saved("profile", "set-limit", "team-a", "8")
        self.assertIn("Set team-a to 8 reviews per hour (was 2).", text)
        config = self.ws.config()
        self.assertEqual({name: row.limit for name, row in config.profiles.items()}, {"team-a": 8, "team-b": 2})
        self.assertEqual(config.repos["projects/app"].profile, "team-a")

    def test_profile_set_limit_reports_the_target_it_replaced_under_the_lock(self) -> None:
        real_set_limit = onboard.set_limit

        def changed_by_another_command(*args, **kwargs):
            # Another command changes the target after this one loaded the settings and before it takes the lock.
            real_set_limit(self.ws.conf, "team-a", 8)
            self.before = self.ws.conf.read_text(encoding="utf-8")
            shutil.rmtree(self.ws.base / "backups")
            return real_set_limit(*args, **kwargs)

        with mock.patch.object(onboard, "set_limit", side_effect=changed_by_another_command):
            text = self.assert_saved("profile", "set-limit", "team-a", "2")
        self.assertIn("Set team-a to 2 reviews per hour (was 8).", text)
        self.assertNotIn("Nothing changed", text)
        self.assertEqual(self.ws.config().profiles["team-a"].limit, 2)

    def test_profile_set_limit_refuses_bad_values_and_ignores_the_current_one(self) -> None:
        self.assertIn("already has 2", self.assert_unchanged("profile", "set-limit", "team-a", "2", rc=0))
        for profile, limit, message in (
            ("nobody", "2", "Unknown profile"),
            ("team-a", "0", "positive"),
            ("team-a", "-1", "positive"),
        ):
            with self.subTest(profile=profile, limit=limit):
                self.assertIn(message, self.assert_unchanged("profile", "set-limit", profile, limit, rc=2))

    def test_root_set_follows_a_moved_folder(self) -> None:
        moved = self.ws.base / "moved code"
        self.ws.root.rename(moved)
        text = self.assert_saved("root", "set", "moved code")  # relative to the current folder
        self.assertIn(f"Set root to {moved}. Mapped repositories found there: 1.", text)
        config = self.ws.config()
        self.assertEqual(config.root, moved)
        self.assertEqual(config.repos["projects/app"].profile, "team-a")
        self.assertEqual(config.state_dir, self.ws.state_dir)

    def test_root_set_names_every_repository_that_would_not_resolve(self) -> None:
        self.ws.append_settings("repo projects/lib team-b\nrepo projects/web team-b\n")
        self.before = self.ws.conf.read_text(encoding="utf-8")
        self.ws.add_repo("../other/projects/web")
        (self.ws.base / "other/projects/lib").mkdir()  # a folder, but not a Git checkout
        text = self.assert_unchanged("root", "set", str(self.ws.base / "other"), rc=2)
        self.assertIn(": projects/app, projects/lib. Nothing changed.", text)
        self.assertNotIn("projects/web", text)
        self.assertIn(f"`{settings_command(self.ws.conf, 'unmap REPO')}`", text)

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_root_set_refuses_a_repository_reached_through_a_symlink_or_a_loop(self) -> None:
        other = self.ws.base / "other"
        (other / "projects").mkdir(parents=True)
        for target in (self.ws.root / "projects/app", other / "projects/app"):
            with self.subTest(target=target):
                (other / "projects/app").symlink_to(target)
                self.assertIn("projects/app", self.assert_unchanged("root", "set", str(other), rc=2))
                (other / "projects/app").unlink()

    def test_root_set_to_the_current_root_changes_nothing(self) -> None:
        self.assertIn("root is already", self.assert_unchanged("root", "set", str(self.ws.root), rc=0))
        settings = onboard.load_document(self.before)
        settings["root"] = self.ws.root.relative_to(self.ws.conf.parent).as_posix()  # relative to the settings file
        self.before = onboard.render_settings(settings)
        self.ws.conf.write_text(self.before, encoding="utf-8")
        self.assertIn("root is already", self.assert_unchanged("root", "set", str(self.ws.root), rc=0))

    def test_root_set_repairs_an_empty_or_missing_root(self) -> None:
        # An empty relative path would lead to the settings folder itself, so choosing that folder must still save.
        for broken in ('root = ""\n', ""):
            with self.subTest(broken=broken):
                self.ws.conf.write_text(broken, encoding="utf-8")
                rc, cap = run(self.ws.argv("root", "set", str(self.ws.base)))
                self.assertEqual(rc, 0, cap.errtext)
                self.assertIn("Set root to ", cap.text)
                self.assertTrue(self.ws.config().root.samefile(self.ws.base))

    def test_root_set_replaces_a_root_that_cannot_be_resolved(self) -> None:
        with mock.patch.object(onboard, "resolve_path", side_effect=RuntimeError("symlink loop")):
            self.assertFalse(onboard._same_root("loop", self.ws.conf, self.ws.root))

    def test_root_set_refuses_an_unusable_folder(self) -> None:
        self.assertIn("does not exist", self.assert_unchanged("root", "set", str(self.ws.base / "none"), rc=2))
        self.assertIn("not a directory", self.assert_unchanged("root", "set", str(self.ws.conf), rc=2))
        for error in (RuntimeError("symlink loop"), OSError("symlink loop")):  # which one depends on the Python version
            with mock.patch.object(cli, "resolve_path", side_effect=[self.ws.conf, error]):
                self.assertIn("cannot resolve loop: symlink loop", self.assert_unchanged("root", "set", "loop", rc=2))

    def test_root_set_checks_the_repositories_again_before_it_saves(self) -> None:
        other = self.ws.base / "other"
        (other / "projects/app/.git").mkdir(parents=True)
        real_write_backup = onboard._write_backup

        def repository_leaves(*args, **kwargs):
            (other / "projects/app").rename(other / "elsewhere")
            return real_write_backup(*args, **kwargs)

        with mock.patch.object(onboard, "_write_backup", side_effect=repository_leaves):
            self.assertIn(": projects/app. Nothing changed.", self.assert_unchanged("root", "set", str(other), rc=2))

    @unittest.skipIf(os.name == "nt", "Windows has no named pipes in folders")
    def test_root_set_refuses_a_checkout_that_a_review_would_refuse(self) -> None:
        (self.ws.base / "other/projects/app").mkdir(parents=True)
        os.mkfifo(self.ws.base / "other/projects/app/.git")
        self.assertIn("projects/app", self.assert_unchanged("root", "set", str(self.ws.base / "other"), rc=2))
        (self.ws.root / "special").mkdir()
        os.mkfifo(self.ws.root / "special/.git")
        self.assertIn("not a Git repository", self.assert_unchanged("map", "special", "team-b", rc=2))

    def test_root_set_checks_the_folder_again_when_nothing_is_mapped(self) -> None:
        settings = onboard.load_document(self.before)
        for table in settings["profiles"].values():
            table["repos"] = []
        self.before = onboard.render_settings(settings)
        self.ws.conf.write_text(self.before, encoding="utf-8")
        other = self.ws.base / "other"
        other.mkdir()
        real_write_backup = onboard._write_backup

        def folder_leaves(*args, **kwargs):
            other.rename(self.ws.base / "elsewhere")
            return real_write_backup(*args, **kwargs)

        with mock.patch.object(onboard, "_write_backup", side_effect=folder_leaves):
            self.assertIn(f"the folder {other} changed", self.assert_unchanged("root", "set", str(other), rc=2))
        with mock.patch.object(onboard, "resolve_path", side_effect=RuntimeError("symlink loop")):
            self.assertFalse(onboard._is_real_folder(self.ws.root))

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_root_set_refuses_a_folder_replaced_by_a_link_before_it_is_read(self) -> None:
        chosen, other = self.ws.base / "chosen", self.ws.base / "other"
        shutil.copytree(self.ws.root, chosen)
        shutil.copytree(self.ws.root, other)
        real_set_root = onboard.set_root

        def after_the_folder_was_replaced(settings, root):
            shutil.rmtree(chosen)
            chosen.symlink_to(other)
            return real_set_root(settings, root)

        with mock.patch.object(onboard, "set_root", side_effect=after_the_folder_was_replaced):
            text = self.assert_unchanged("root", "set", str(chosen), rc=2)
        self.assertIn("chosen changed. Nothing changed.", text)

    def test_root_set_saves_the_new_name_after_a_rename_that_changes_only_the_case(self) -> None:
        renamed = self.ws.root.with_name(self.ws.root.name.swapcase())
        self.ws.root.rename(renamed)
        self.assertIn(f"Set root to {renamed}.", self.assert_saved("root", "set", str(renamed)))
        self.assertEqual(onboard.load_document(self.ws.conf.read_text(encoding="utf-8"))["root"], str(renamed))

    def test_root_is_saved_as_it_is_spelled_on_disk(self) -> None:
        root = self.ws.root.resolve()
        typed = root.with_name(root.name.swapcase())
        with mock.patch.object(onboard.os.path, "samefile", return_value=True):
            self.assertEqual(spelled_on_disk(typed), root)
        with mock.patch.object(onboard.os.path, "samefile", return_value=False):
            self.assertEqual(spelled_on_disk(typed), typed)
        with mock.patch.object(onboard.os, "listdir", side_effect=PermissionError):
            self.assertEqual(spelled_on_disk(typed), typed)

    def test_a_root_renamed_only_in_case_is_a_change(self) -> None:
        with mock.patch.object(onboard, "resolve_path", return_value=PureWindowsPath("C:/Code")):
            self.assertFalse(onboard._same_root("C:/Code", self.ws.conf, PureWindowsPath("C:/code")))
            self.assertTrue(onboard._same_root("C:/Code", self.ws.conf, PureWindowsPath("C:/Code")))
        root = self.ws.root
        with mock.patch.object(onboard, "resolve_path", return_value=root):  # Windows resolves to the case on disk
            self.assertFalse(onboard._same_root(str(root).swapcase(), self.ws.conf, root))
            self.assertTrue(onboard._same_root(str(root), self.ws.conf, root))

    def test_root_set_without_settings_points_to_the_first_step(self) -> None:
        rc, cap = run(["--config", str(self.ws.base / "none.toml"), "root", "set", str(self.ws.root)])
        self.assertEqual(rc, 2)
        self.assertIn(settings_command(self.ws.base / "none.toml", "add <repo>"), cap.errtext)


class ProfileNameCaseCollisionTests(unittest.TestCase):
    """A settings file that holds two names differing only by case fails every command that loads it."""

    def setUp(self) -> None:
        self.ws = Workspace(self)
        # The converter refuses such names, so this file is written by hand.
        self.ws.conf.write_text(
            f"root = {toml_path(self.ws.root)}\nstate = {toml_path(self.ws.state_dir)}\n"
            '[profiles.TeamA]\nreviews-per-hour = 2\nrepos = ["projects/app"]\n'
            "[profiles.teama]\nreviews-per-hour = 2\n",
            encoding="utf-8",
        )

    def test_every_command_names_both_profiles_and_changes_nothing(self) -> None:
        for argv in (
            self.ws.argv("check-config"),
            self.ws.argv("login", "TeamA"),
            self.ws.argv("review", "projects/app"),
            self.ws.argv("request", "start", "projects/app", "--base", "main", "--profile", "TeamA"),
        ):
            with self.subTest(argv=argv):
                rc, cap = run(argv)
                self.assertEqual(rc, 2)
                self.assertIn("profile 'teama' differs from 'TeamA' only by case", cap.errtext)
                self.assertIn("rename one of them in the settings file", cap.errtext)


class SetupCommandTests(unittest.TestCase):
    """`fluffle setup` through main(). run_setup is replaced, and the settings folder is a temporary directory."""

    def setUp(self) -> None:
        self.ws = Workspace(self)
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name).resolve()
        run_setup = mock.patch.object(cli.setup, "run_setup", return_value=True)
        self.run_setup = run_setup.start()
        self.addCleanup(run_setup.stop)
        home_patch = mock.patch.object(cli, "user_config_dir", return_value=self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)

    def test_check_when_ready_exits_zero(self) -> None:
        rc, cap = run(self.ws.argv("setup", "--check"))
        self.assertEqual(rc, 0)
        self.assertIn("Fluffle is ready.", cap.text)
        self.assertTrue(self.run_setup.call_args.kwargs["check_only"])
        self.assertEqual(self.run_setup.call_args.kwargs["home"], self.home)
        self.assertEqual(self.run_setup.call_args.kwargs["settings_path"], self.ws.conf.resolve())

    def test_missing_default_settings_file_is_normal_on_first_run(self) -> None:
        with mock.patch.dict(os.environ, {"FLUFFLE_CONFIG": ""}):
            rc, cap = run(["setup", "--check"])
        self.assertEqual(rc, 0)
        self.assertIn("Fluffle is ready.", cap.text)
        self.assertNotIn("selected settings file does not exist", cap.text)

    def test_default_settings_path_that_is_directory_fails(self) -> None:
        (self.home / "config.toml").mkdir()
        with mock.patch.dict(os.environ, {"FLUFFLE_CONFIG": ""}):
            rc, cap = run(["setup", "--check"])
        self.assertEqual(rc, 1)
        self.assertIn("[FAIL] selected settings file is not a regular file", cap.text)

    def test_check_honors_environment_settings_path(self) -> None:
        env_settings = self.ws.base / "environment.toml"
        env_settings.write_text(toml_settings("root .\ncontext environment-context\n"), encoding="utf-8")
        with mock.patch.dict(os.environ, {"FLUFFLE_CONFIG": str(env_settings)}):
            run(["setup", "--check"])
        self.assertEqual(self.run_setup.call_args.kwargs["settings_path"], env_settings.resolve())
        self.assertEqual(self.run_setup.call_args.kwargs["context"], "environment-context")

    def test_local_settings_file_is_not_discovered(self) -> None:
        import argparse

        with (
            mock.patch.object(cli.Path, "is_file", return_value=True),
            mock.patch.object(cli, "legacy_settings", return_value=None),
        ):
            found = cli._config_path(argparse.Namespace(config=None, command="list"))
        self.assertNotEqual(found, Path("config.toml"))

    def test_first_run_names_fluffle_add_as_the_next_step(self) -> None:
        with mock.patch.dict(os.environ, {"FLUFFLE_CONFIG": ""}):
            rc, cap = run(["setup"])
        self.assertEqual(rc, 0)
        self.assertIn(f"Fluffle is ready. Next step: {cli.setup.NEXT_STEP_COMMAND}", cap.text)

    def test_settings_without_a_mapped_repository_still_name_fluffle_add(self) -> None:
        # The dashboard's "Save repository root" writes a settings file with no profiles or mappings.
        root_only = self.ws.base / "root-only.toml"
        root_only.write_text(toml_settings(f"root {self.ws.base}\n"), encoding="utf-8")
        rc, cap = run(["--config", str(root_only), "setup"])
        self.assertEqual(rc, 0)
        self.assertIn(f"Fluffle is ready. Next step: {cli.setup.NEXT_STEP_COMMAND}", cap.text)

    def test_configured_machine_names_a_review_as_the_next_step(self) -> None:
        rc, cap = run(self.ws.argv("setup"))
        self.assertEqual(rc, 0)
        self.assertIn(f"Fluffle is ready. Next step: {cli.setup.REVIEW_COMMAND}", cap.text)

    def test_not_ready_exits_one_and_says_what_to_do(self) -> None:
        self.run_setup.return_value = False
        rc, cap = run(self.ws.argv("setup", "--check"))
        self.assertEqual(rc, 1)
        self.assertIn("Fix the items above, then run `fluffle setup` again.", cap.text)
        self.assertNotIn("Fluffle is ready.", cap.text)

    def test_without_check_the_setup_is_not_check_only(self) -> None:
        run(self.ws.argv("setup"))
        self.assertFalse(self.run_setup.call_args.kwargs["check_only"])

    def test_yes_skips_the_prompt(self) -> None:
        with mock.patch.object(cli.Confirm, "ask", return_value=False) as confirm:
            run(self.ws.argv("setup", "--yes"))
            answered = self.run_setup.call_args.kwargs["ask"]("Run `brew install git` now?")
        confirm.assert_not_called()
        self.assertTrue(answered)

    def test_without_yes_the_prompt_is_asked(self) -> None:
        terminal = mock.patch.object(cli.sys, "stdin", mock.Mock(isatty=lambda: True))
        with terminal, mock.patch.object(cli.Confirm, "ask", return_value=False) as confirm:
            run(self.ws.argv("setup"))
            answered = self.run_setup.call_args.kwargs["ask"]("Run `brew install git` now?")
        confirm.assert_called_once()
        self.assertEqual(confirm.call_args.args[0], "Run `brew install git` now?")
        self.assertFalse(answered)

    def test_broken_settings_fail_setup_check_but_environment_check_continues(self) -> None:
        self.ws.conf.write_text("this is not a valid line\n", encoding="utf-8")
        rc, cap = run(self.ws.argv("setup", "--check"))
        self.assertIn("[FAIL]", cap.text)
        self.run_setup.assert_called_once()
        self.assertEqual(rc, 1)

    def test_explicit_context_does_not_skip_settings_validation(self) -> None:
        self.ws.conf.write_text("this is not a valid line\n", encoding="utf-8")
        rc, cap = run(self.ws.argv("--docker-context", "from-flag", "setup", "--check"))
        self.assertIn("[FAIL]", cap.text)
        self.assertEqual(self.run_setup.call_args.kwargs["context"], "from-flag")
        self.assertEqual(rc, 1)

    def test_settings_context_is_used_when_no_flag_is_given(self) -> None:
        self.ws.append_settings("context from-file\n")
        run(self.ws.argv("setup", "--check"))
        self.assertEqual(self.run_setup.call_args.kwargs["context"], "from-file")

    def test_config_flag_settings_path_is_used(self) -> None:
        selected = self.ws.base / "selected.toml"
        selected.write_text(toml_settings("root .\ncontext explicit-context\n"), encoding="utf-8")
        run(["--config", str(selected), "setup", "--check"])
        self.assertEqual(self.run_setup.call_args.kwargs["settings_path"], selected.resolve())
        self.assertEqual(self.run_setup.call_args.kwargs["context"], "explicit-context")

    def test_docker_context_flag_beats_the_settings_context(self) -> None:
        self.ws.append_settings("context from-file\n")
        run(self.ws.argv("--docker-context", "from-flag", "setup", "--check"))
        self.assertEqual(self.run_setup.call_args.kwargs["context"], "from-flag")

    def test_no_settings_file_means_no_context(self) -> None:
        missing = self.ws.base / "absent.toml"
        rc, cap = run(["--config", str(missing), "setup", "--check"])
        self.assertEqual(rc, 1)
        self.assertIn("[FAIL] selected settings file does not exist", cap.text)
        self.assertIsNone(self.run_setup.call_args.kwargs["context"])


class DamagedIndexTests(unittest.TestCase):
    def test_history_shows_a_run_whose_line_was_cut_short(self) -> None:
        ws = Workspace(self)
        ws.state.append_run({"request_id": "run-0"})
        with ws.state.runs_csv.open("a", encoding="utf-8", newline="") as stream:
            stream.write("run-cut,2026-02-01T00:00:00Z")
        ws.state.append_run({"request_id": "run-next"})
        for flags in ([], ["--wide"], ["--json"]):
            with self.subTest(flags=flags):
                rc, cap = run(ws.argv("history", *flags))
                self.assertEqual(rc, 0, cap.errtext)
                for name in ("run-0", "run-cut", "run-next"):
                    self.assertIn(name, cap.text)


class LegacySettingsTests(unittest.TestCase):
    """An old-format profiles.conf next to a missing config.toml: commands refuse, and setup converts it."""

    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.home = self.ws.base / ".fluffle"
        self.home.mkdir()
        self.legacy = self.home / "profiles.conf"
        self.legacy_text = f"# my settings\nroot {self.ws.root}\nprofile team-a 2\nrepo projects/app team-a\n"
        self.legacy.write_text(self.legacy_text, encoding="utf-8")
        self.settings = self.home / "config.toml"
        run_setup = mock.patch.object(cli.setup, "run_setup", return_value=True)
        self.run_setup = run_setup.start()
        self.addCleanup(run_setup.stop)
        for patcher in (
            mock.patch.object(cli, "user_config_dir", return_value=self.home),
            mock.patch.dict(os.environ, {"FLUFFLE_CONFIG": ""}),
            mock.patch.object(cli.sys, "stdin", mock.Mock(isatty=lambda: True)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_command_refuses_and_names_setup(self) -> None:
        for argv in (["list"], ["--config", str(self.settings), "check-config"]):
            with self.subTest(argv=argv):
                rc, cap = run(argv)
                self.assertEqual(rc, 2)
                message = " ".join(cap.errtext.split())
                self.assertIn(f"{self.legacy} uses the old format", message)
                self.assertIn("Run `fluffle setup` to convert it", message)
        self.assertFalse(self.settings.exists())

    def test_an_explicit_path_outside_the_default_folder_names_it_in_the_setup_command(self) -> None:
        other = self.ws.base / "other"
        other.mkdir()
        (other / "profiles.conf").write_text(self.legacy_text, encoding="utf-8")
        rc, cap = run(["--config", str(other / "config.toml"), "list"])
        self.assertEqual(rc, 2)
        self.assertIn(
            f"Run `fluffle --config {_shell_quote(str(other / 'config.toml'))} setup` to convert it", cap.errtext
        )

    def test_another_folder_named_like_the_default_is_still_named_in_the_setup_command(self) -> None:
        other = self.ws.base / "other" / ".fluffle"
        other.mkdir(parents=True)
        (other / "profiles.conf").write_text(self.legacy_text, encoding="utf-8")
        rc, cap = run(["--config", str(other / "config.toml"), "list"])
        self.assertEqual(rc, 2)
        self.assertIn(
            f"Run `fluffle --config {_shell_quote(str(other / 'config.toml'))} setup` to convert it", cap.errtext
        )

    def test_the_default_file_is_named_when_the_environment_selects_another_one(self) -> None:
        with mock.patch.dict(os.environ, {"FLUFFLE_CONFIG": str(self.ws.base / "elsewhere.toml")}):
            rc, cap = run(["--config", str(self.settings), "list"])
        self.assertEqual(rc, 2)
        self.assertIn(f"Run `fluffle --config {_shell_quote(str(self.settings))} setup` to convert it", cap.errtext)

    def test_doctor_finishes_its_report(self) -> None:
        with mock.patch.object(cli.docker, "check_daemon", return_value=(True, "27.0")):
            rc, cap = run(["doctor"])
        self.assertEqual(rc, 1)
        self.assertEqual((cap.text + cap.errtext).count("uses the old format"), 1)
        self.assertIn("[FAIL] the settings file could not be loaded", cap.text)
        self.assertIn("Dockerfile present", cap.text)

    def test_setup_check_on_a_selected_path_reports_only_the_conversion(self) -> None:
        rc, cap = run(["--config", str(self.settings), "setup", "--check"])
        self.assertEqual(rc, 1)
        self.assertEqual(cap.text.count("[FAIL]"), 1)
        self.assertNotIn("does not exist", cap.text)

    def test_setup_without_a_terminal_declines_the_conversion(self) -> None:
        with mock.patch.object(cli.sys, "stdin", io.StringIO("\n")):
            rc, cap = run(["setup"])
        self.assertEqual(rc, 1)
        self.assertIn("Pass --yes to convert without a question", cap.text)
        self.assertFalse(self.settings.exists())

    def test_setup_asks_only_at_a_terminal_before_running_a_command(self) -> None:
        run(["setup", "--check"])
        ask = self.run_setup.call_args.kwargs["ask"]
        with mock.patch.object(cli.Confirm, "ask", return_value=True) as confirm:
            self.assertTrue(ask("Install Git?"))
            for stdin in (None, io.StringIO("\n")):  # a blank line in piped input is not an answer
                with self.subTest(stdin=stdin), mock.patch.object(cli.sys, "stdin", stdin):
                    self.assertFalse(ask("Install Git?"))
        confirm.assert_called_once()
        with mock.patch.object(cli.Confirm, "ask", side_effect=EOFError):
            self.assertFalse(ask("Install Git?"))

    def test_setup_with_a_closed_input_declines_the_conversion(self) -> None:
        with mock.patch.object(cli.sys, "stdin", None):
            rc, cap = run(["setup"])
        self.assertEqual(rc, 1)
        self.assertIn("Pass --yes to convert without a question", cap.text)
        self.assertFalse(self.settings.exists())

    def test_setup_uses_the_docker_context_of_old_settings_it_did_not_convert(self) -> None:
        self.legacy.write_text(self.legacy_text + "context colima\n", encoding="utf-8")
        no_terminal = mock.patch.object(cli.sys, "stdin", io.StringIO(""))
        for argv, context in (
            (["setup", "--check"], "colima"),
            (["setup"], "colima"),
            (["--docker-context", "other", "setup", "--check"], "other"),
        ):
            with self.subTest(argv=argv), no_terminal:
                self.assertEqual(run(argv)[0], 1)
                self.assertEqual(self.run_setup.call_args.kwargs["context"], context)
        self.assertFalse(self.settings.exists())

    def test_setup_check_uses_the_docker_context_of_an_old_file_that_was_selected_directly(self) -> None:
        self.legacy.write_text(self.legacy_text + "context colima\n", encoding="utf-8")
        for flags, context in (([], "colima"), (["--docker-context", "other"], "other")):
            with self.subTest(context=context):
                rc, cap = run([*flags, "--config", str(self.legacy), "setup", "--check"])
                self.assertEqual(rc, 1)
                self.assertIn("old", cap.text)
                self.assertEqual(self.run_setup.call_args.kwargs["context"], context)

    def test_setup_check_says_why_old_settings_cannot_be_converted(self) -> None:
        # The context counts when only the root folder is gone. A line that cannot be read leaves the active context.
        gone = self.ws.base / "gone"
        for text, reason, context in (
            (f"root {gone}\ncontext colima\n", f"Create it, or change root in {self.legacy} and run setup", "colima"),
            (f"root {self.ws.root}\ncontext colima\nprofile team-a many\n", "line 3: reviews-per-hour", None),
        ):
            with self.subTest(reason=reason):
                self.legacy.write_text(text, encoding="utf-8")
                rc, cap = run(["setup", "--check"])
                self.assertEqual(rc, 1)
                self.assertIn(f"[FAIL] {self.legacy} cannot be converted yet: ", cap.text)
                self.assertIn(reason, cap.text)
                self.assertEqual(self.run_setup.call_args.kwargs["context"], context)

    def test_closing_the_input_at_the_question_declines_the_conversion(self) -> None:
        with mock.patch.object(cli.Confirm, "ask", side_effect=EOFError):
            rc, cap = run(["setup"])
        self.assertEqual(rc, 1)
        self.assertIn("[FAIL] Fluffle now keeps settings in config.toml", cap.text)
        self.assertFalse(self.settings.exists())

    def test_setup_converts_the_old_file_and_keeps_it(self) -> None:
        with mock.patch.object(cli.Confirm, "ask", return_value=True) as confirm:
            rc, cap = run(["setup"])
        self.assertEqual(rc, 0, cap.text)
        self.assertIn("Convert the old-format settings", confirm.call_args.args[0])
        self.assertIn(f"[PASS] converted {self.legacy} to {self.settings}", cap.text)
        config = cli.parse_config(self.settings)
        self.assertEqual(config.repos["projects/app"].profile, "team-a")
        self.assertEqual(config.profiles["team-a"].limit, 2)
        self.assertEqual(self.legacy.read_text(encoding="utf-8"), self.legacy_text)
        (copy,) = (self.home / "backups").iterdir()
        self.assertRegex(copy.name, r"^profiles\.\d{8}T\d{6}Z\.conf$")
        self.assertEqual(copy.read_text(encoding="utf-8"), self.legacy_text)
        self.assertIn(f"a copy of the old file is in {copy}", cap.text)
        self.assertEqual(self.run_setup.call_args.kwargs["settings_path"], self.settings)
        self.assertEqual(run(["list", "--no-auth-check"])[0], 0)

    def test_setup_with_yes_converts_without_asking(self) -> None:
        with mock.patch.object(cli.Confirm, "ask") as confirm:
            rc, _cap = run(["setup", "--yes"])
        self.assertEqual(rc, 0)
        confirm.assert_not_called()
        self.assertIn("team-a", cli.parse_config(self.settings).profiles)

    def test_setup_check_reports_the_old_file_and_writes_nothing(self) -> None:
        with mock.patch.object(cli.Confirm, "ask") as confirm:
            rc, cap = run(["setup", "--check"])
        self.assertEqual(rc, 1)
        confirm.assert_not_called()
        self.assertIn(f"[FAIL] Fluffle now keeps settings in config.toml, and {self.legacy}", cap.text)
        self.assertFalse(self.settings.exists())
        self.assertFalse((self.home / "backups").exists())
        self.assertTrue(self.run_setup.call_args.kwargs["check_only"])

    def test_declining_the_conversion_fails_and_writes_nothing(self) -> None:
        with mock.patch.object(cli.Confirm, "ask", return_value=False):
            rc, cap = run(["setup"])
        self.assertEqual(rc, 1)
        self.assertIn("[FAIL] Fluffle now keeps settings in config.toml", cap.text)
        self.assertIn("Fix the items above", cap.text)
        self.assertFalse(self.settings.exists())
        self.assertEqual(self.legacy.read_text(encoding="utf-8"), self.legacy_text)

    def test_a_malformed_old_file_is_reported_and_nothing_is_written(self) -> None:
        self.legacy.write_text(f"root {self.ws.root}\nprofile team-a many\n", encoding="utf-8")
        with mock.patch.object(cli.Confirm, "ask", return_value=True):
            rc, cap = run(["setup"])
        self.assertEqual(rc, 1)
        self.assertIn(f"[FAIL] could not convert {self.legacy}: line 2: reviews-per-hour", cap.text)
        self.assertFalse(self.settings.exists())
        self.assertFalse((self.home / "backups").exists())


class DispatchTests(unittest.TestCase):
    def test_cli_module_entry_point_exits_with_main_result(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(sys, "argv", ["fluffle", "--config", str(Path(tmp) / "missing.toml"), "check-config"]),
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as raised,
        ):
            runpy.run_path(cli.__file__, run_name="__main__")
        self.assertEqual(raised.exception.code, 2)

    def test_main_without_arguments_prints_the_guide(self) -> None:
        rc, cap = run([])
        self.assertEqual(rc, 0)
        self.assertIn("fluffle add", cap.text)

    def test_missing_settings_are_a_usage_error_with_a_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rc, cap = run(["--config", str(Path(tmp) / "none.toml"), "list"])
        self.assertEqual(rc, 2)
        self.assertIn(settings_command(Path(tmp) / "none.toml", "add <repo>"), cap.errtext)

    def test_settings_context_is_used_when_no_flag_is_given(self) -> None:
        ws = Workspace(self)
        ws.append_settings("context from-file\n")
        cmd = mock.Mock(return_value=0)
        with mock.patch.dict(cli.COMMANDS, {"list": cmd}):
            run(ws.argv("list", "--no-auth-check"))
        self.assertEqual(cmd.call_args.args[3], "from-file")

    def test_every_command_name_is_wired(self) -> None:
        self.assertEqual(
            set(cli.COMMANDS),
            {
                "add",
                "map",
                "unmap",
                "profile",
                "stop",
                "logs",
                "request",
                "hosted",
                "greptile",
                "worker",
                "login",
                "status",
                "list",
                "usage",
                "upstream",
                "history",
                "review",
                "dashboard",
                "check-config",
                "batch",
                "prune",
            },
        )


class ModuleEntryTests(unittest.TestCase):
    def test_python_dash_m_runs_the_cli(self) -> None:
        import runpy

        with mock.patch.object(sys, "argv", ["fluffle", "--version"]), self.assertRaises(SystemExit) as ctx:
            runpy.run_module("fluffle", run_name="__main__")
        self.assertEqual(ctx.exception.code, 0)


class ArchiveWorkerCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.endpoint = [
            "--host",
            "worker.example.com",
            "--user",
            "worker",
            "--worker-id",
            "worker-example",
            "--identity-file",
            str(self.ws.base / "identity"),
            "--known-hosts-file",
            str(self.ws.base / "known-hosts"),
        ]
        self.image = "sha256:" + "1" * 64
        self.checkout_root = self.ws.base / "checkouts"
        self.policy = [
            "--worker-id",
            "worker-example",
            "--image",
            self.image,
            "--allow-profile",
            "team-a",
            "--checkout-root",
            str(self.checkout_root),
        ]

    def test_archive_export_and_verify(self) -> None:
        path = self.ws.base / "archive"
        self.assertEqual(run(self.ws.argv("archive", "export", str(path)))[0], 0)
        self.assertIn("Verified", run(self.ws.argv("archive", "verify", str(path)))[1].text)
        self.ws.conf.unlink()
        self.assertEqual(run(self.ws.argv("archive", "export", str(path) + "-new"))[0], 0)
        with (
            mock.patch.object(cli.archive, "export_encrypted", return_value=path) as export,
            mock.patch.object(cli.archive, "verify_encrypted", return_value={"files": {}}),
        ):
            argv = self.ws.argv("archive", "export", str(path), "--recipient-file", "public", "--include-requests")
            self.assertEqual(run(argv)[0], 0)
            self.assertTrue(export.call_args.kwargs["include_requests"])
            self.assertEqual(run(self.ws.argv("archive", "verify", str(path), "--identity-file", "private"))[0], 0)

    def test_archive_show_dispatches_plain_and_encrypted(self) -> None:
        argv = self.ws.argv("archive", "show", "archive", "run-example")
        with (
            mock.patch.object(cli.archive, "read_artifact", return_value="original report") as plain,
            mock.patch.object(cli.archive, "read_encrypted_artifact", return_value="retained log") as encrypted,
        ):
            self.assertEqual(run(argv)[1].text, "original report")
            self.assertEqual(run([*argv, "--identity-file", "private", "--artifact", "log"])[1].text, "retained log")
            self.assertEqual(plain.call_args.args[-1], "report")
            self.assertEqual(encrypted.call_args.args[-1], "log")

    def test_archive_restore_dispatches_plain_and_encrypted_and_refuses_existing_destination(self) -> None:
        path = self.ws.base / "archive"
        destination = self.ws.base / "restored"
        argv = self.ws.argv("archive", "restore", str(path), "req-example", str(destination))
        with (
            mock.patch.object(cli.archive, "replay_request", return_value=contextlib.nullcontext(path)) as plain,
            mock.patch.object(
                cli.archive, "replay_encrypted_request", return_value=contextlib.nullcontext(path)
            ) as age,
            mock.patch.object(cli.archive, "copy_checkout") as copy,
        ):
            self.assertEqual(run(argv)[0], 0)
            self.assertEqual(run([*argv, "--identity-file", "private"])[0], 0)
            plain.assert_called_once()
            age.assert_called_once()
            self.assertEqual(copy.call_count, 2)
            destination.mkdir()
            self.assertEqual(run(argv)[0], 2)

    def test_worker_prepare_records_identity_only_when_requested(self) -> None:
        with (
            mock.patch.object(cli, "RequestStore") as store,
            mock.patch.object(onboard, "gh_identity", return_value=onboard.GhIdentity("alice-example")) as gh,
        ):
            store.return_value.create.return_value = {"id": "req-example"}
            argv = self.ws.argv("worker", "prepare", "projects/app")
            self.assertEqual(run(argv)[0], 2)
            self.assertEqual(run([*argv, "--base", "main"])[0], 0)
            gh.assert_not_called()
            self.assertEqual(run([*argv, "--uncommitted", "--record-github-account"])[0], 0)
            self.assertEqual(store.return_value.create.call_args.kwargs["github_account"], "alice-example")
            # The request gets the key the repository is mapped under, as in the dashboard.
            with mock.patch.object(onboard, "mapped_key", return_value="projects/APP"):
                self.assertEqual(run([*argv, "--base", "main"])[0], 0)
            self.assertEqual(store.return_value.create.call_args.args[1], "projects/APP")
            gh.side_effect = onboard.GhError("sign in")
            self.assertEqual(run([*argv, "--uncommitted", "--record-github-account"])[0], 2)
            with mock.patch.object(cli, "_resolve_repo", return_value=self.ws.base):
                self.assertEqual(run([*argv, "--uncommitted"])[0], 2)

    def test_worker_prepare_holds_a_checkout_to_the_same_metadata_rule(self) -> None:
        argv = self.ws.argv("worker", "prepare", "projects/app", "--uncommitted")
        first, second = (review.MetadataAdmission(True, None, (1, number)) for number in (10, 11))
        with mock.patch.object(cli, "RequestStore") as store:
            store.return_value.create.return_value = {"id": "req-example"}
            with mock.patch.object(review, "admit_metadata", return_value=review.MetadataAdmission(False, None)):
                rc, output = run(argv)
            self.assertEqual(rc, 2)
            self.assertIn("Nothing was saved", output.errtext)
            store.return_value.create.assert_not_called()
            with mock.patch.object(review, "admit_metadata", side_effect=[first, first, second]):
                self.assertEqual(run(argv)[0], 0)
                still_admitted = store.return_value.create.call_args.kwargs["still_admitted"]
                self.assertTrue(still_admitted())
                self.assertFalse(still_admitted())

    def test_worker_routes_submit_and_status(self) -> None:
        with (
            mock.patch.object(cli.worker_client, "submit", return_value={"status": "queued"}) as submit,
            mock.patch.object(cli.worker_client, "operation", return_value={"status": "running"}) as status,
        ):
            argv = [
                "worker",
                "submit",
                "run-example",
                *self.endpoint,
                "--request-id",
                "req-example",
                "--profile",
                "team-a",
                "--send-history",
            ]
            self.assertEqual(run(self.ws.argv(*argv))[0], 0)
            self.ws.conf.unlink()
            self.assertEqual(run(self.ws.argv("worker", "status", "run-example", *self.endpoint))[0], 0)
            submit.assert_called_once()
            self.assertEqual(status.call_args.args[-2:], ("status", "run-example"))

    def test_worker_submit_prints_generated_run_id_before_transport_failure(self) -> None:
        attempt = "run-" + "a" * 32
        argv = self.ws.argv(
            "worker", "submit", *self.endpoint, "--request-id", "req-example", "--profile", "team-a", "--send-history"
        )
        with (
            mock.patch.object(cli.worker_client, "run_id", return_value=attempt),
            mock.patch.object(cli.worker_client, "submit", side_effect=ConfigError("Connection lost.")) as submit,
        ):
            code, output = run(argv)
        self.assertEqual(code, 2)
        self.assertIn(f"Remote review run ID: {attempt}", output.errtext)
        self.assertEqual(submit.call_args.args[-3:], ("req-example", attempt, "team-a"))

    def test_server_launches_queued_runs_with_fixed_arguments(self) -> None:
        argv = self.ws.argv("--docker-context", "rootless", "worker", "serve", *self.policy)
        with (
            mock.patch.object(docker, "verify_worker_runtime") as verify,
            mock.patch.object(cli.worker, "WorkerService") as service,
            mock.patch.object(cli.subprocess, "Popen") as spawn,
        ):
            service.return_value.handle.return_value = {"status": "queued", "run_id": "run-example"}
            for line in ('{"op":"submit","worker_id":"worker-example"}', "not json"):
                with io.TextIOWrapper(io.BytesIO(line.encode())) as stream, mock.patch.object(cli.sys, "stdin", stream):
                    self.assertEqual(run(argv)[0], 0)
            verify.assert_not_called()
            spawn.assert_called_once()
            self.assertIn("_run", spawn.call_args.args[0])
            self.assertTrue(spawn.call_args.kwargs["start_new_session"])
            self.assertEqual(run(self.ws.argv("worker", "serve", *self.policy))[0], 2)
            service.return_value.run_job.return_value = 0
            self.assertEqual(
                run(self.ws.argv("--docker-context", "rootless", "worker", "_run", *self.policy, "run-example"))[0], 0
            )
            service.return_value.run_job.assert_called_once()
            verify.assert_not_called()

    def test_worker_login_uses_rootless_runner(self) -> None:
        argv = self.ws.argv("--docker-context", "rootless", "worker", "login", "team-a", "--image", self.image)
        with (
            mock.patch.object(docker, "verify_worker_runtime"),
            mock.patch.object(docker, "run_container", return_value=0) as execute,
        ):
            self.assertEqual(run(argv)[0], 0)
        self.assertIn("0:0", execute.call_args.args[0])

    def test_worker_launch_failure_keeps_the_job_queued(self) -> None:
        argv = self.ws.argv("--docker-context", "rootless", "worker", "serve", *self.policy)
        line = b'{"op":"submit","worker_id":"worker-example"}\n'
        with (
            mock.patch.object(docker, "verify_worker_runtime"),
            mock.patch.object(cli.worker, "WorkerService") as service,
            mock.patch.object(cli.subprocess, "Popen", side_effect=OSError("Could not launch.")) as spawn,
            io.TextIOWrapper(io.BytesIO(line)) as stream,
            mock.patch.object(cli.sys, "stdin", stream),
        ):
            service.return_value.handle.return_value = {"status": "queued", "run_id": "run-example"}
            code, output = run(argv)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.text)["status"], "queued")
        self.assertIn("Worker launch delayed", output.errtext)
        command = spawn.call_args.args[0]
        self.assertEqual(command[command.index("--checkout-root") + 1], str(self.checkout_root))

    def test_server_validates_stop_and_calls_exact_attempt_cleanup(self) -> None:
        argv = self.ws.argv("--docker-context", "rootless", "worker", "serve", *self.policy)
        line = b'{"op":"stop","run_id":"run-example","worker_id":"worker-example"}\n'
        with (
            mock.patch.object(cli.worker, "WorkerService") as service,
            mock.patch.object(
                docker, "verify_worker_runtime", side_effect=docker.DockerError("Current context unavailable.")
            ),
        ):
            service.return_value.handle.return_value = {"status": "stopping", "run_id": "run-example"}
            service.return_value.stop_job.return_value = {"status": "stopped"}
            with io.TextIOWrapper(io.BytesIO(line)) as stream, mock.patch.object(cli.sys, "stdin", stream):
                self.assertEqual(json.loads(run(argv)[1].text)["status"], "stopped")
            service.return_value.stop_job.assert_called_once()
            with (
                io.TextIOWrapper(io.BytesIO(line)) as stream,
                mock.patch.object(cli.sys, "stdin", stream),
                mock.patch.object(cli.worker, "_MAX_ENVELOPE", 3),
            ):
                self.assertIn("error", json.loads(run(argv)[1].text))

    def test_server_reconciles_attempt_on_status(self) -> None:
        argv = self.ws.argv("--docker-context", "rootless", "worker", "serve", *self.policy)
        line = b'{"op":"status","run_id":"run-example","worker_id":"worker-example"}\n'
        with (
            mock.patch.object(cli.worker, "WorkerService") as service,
            io.TextIOWrapper(io.BytesIO(line)) as stream,
            mock.patch.object(cli.sys, "stdin", stream),
        ):
            service.return_value.handle.return_value = {"status": "unknown", "run_id": "run-example"}
            service.return_value.status_job.return_value = {"status": "complete", "run_id": "run-example"}
            self.assertEqual(json.loads(run(argv)[1].text)["status"], "complete")
            service.return_value.status_job.assert_called_once()

    def test_grouped_start_can_preserve_the_active_github_login(self) -> None:
        argv = self.ws.argv(
            "request", "start", "projects/app", "--base", "main", "--profile", "team-a", "--record-github-account"
        )
        with (
            mock.patch.object(docker, "active_context", return_value="local"),
            mock.patch.object(cli.grouped, "GroupedReviews") as grouped,
            mock.patch.object(onboard, "gh_identity", return_value=onboard.GhIdentity("alice-example")),
        ):
            grouped.return_value.create.return_value = ({"id": "req-example"}, [])
            grouped.return_value.execute.return_value = 0
            self.assertEqual(run(argv)[0], 0)
            self.assertEqual(grouped.return_value.create.call_args.kwargs["github_account"], "alice-example")


class PruneCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)
        patcher = mock.patch.object(cli.retention.docker, "list_fence_containers", return_value=[])
        self.fences = patcher.start()
        self.addCleanup(patcher.stop)

    def old_report(self) -> Path:
        report = self.ws.state.review_dir("team-a") / "run-old.txt"
        report.write_text("findings", encoding="utf-8")
        stamp = time.time() - 40 * 24 * 3600
        os.utime(report, (stamp, stamp))
        return report

    def test_dry_run_prints_a_table_and_removes_nothing(self) -> None:
        report = self.old_report()
        self.fences.return_value = None
        rc, output = run(self.ws.argv("prune", "--dry-run"))
        self.assertEqual(rc, 0, output.errtext)
        self.assertTrue(report.exists())
        for text in ("Would remove", "reports", "create fences", "skipped: Docker context", "Dry run", "No --archive"):
            self.assertIn(text, output.text)

    def test_prune_removes_old_reports_and_logs_explains_what_was_pruned(self) -> None:
        report = self.old_report()
        self.ws.state.append_run({"request_id": "run-old", "profile": "team-a", "output_path": str(report)})
        rc, output = run(self.ws.argv("prune", "--older-than", "2w"))
        self.assertEqual(rc, 0, output.errtext)
        self.assertFalse(report.exists())
        self.assertIn("Removed", output.text)
        self.assertNotIn("Dry run", output.text)
        rc, output = run(self.ws.argv("logs", "run-old"))
        self.assertEqual(rc, 1)
        message = " ".join(output.text.split())
        self.assertIn("removed the report for run-old", message)
        self.assertIn("fluffle archive show", message)
        rc, output = run(self.ws.argv("runs", "--json"))
        self.assertEqual([row["request_id"] for row in json.loads(output.text)], ["run-old"])

    def test_remove_fences_confirms_removal_of_old_fences(self) -> None:
        fence = cli.retention.docker.FenceContainer("id-old", "fluffle-run-old", time.time() - 40 * 24 * 3600)
        self.fences.return_value = [fence]
        with mock.patch.object(cli.retention.docker, "remove_fence_container", return_value=True) as rm:
            rc, output = run(self.ws.argv("prune"))
            self.assertEqual(rc, 0, output.errtext)
            rm.assert_not_called()
            self.assertIn("needs --remove-fences", " ".join(output.text.split()))
            rc, output = run(self.ws.argv("prune", "--remove-fences"))
        self.assertEqual(rc, 0, output.errtext)
        self.assertEqual(rm.call_args.args[1], fence)

    def test_options_are_checked_before_anything_is_removed(self) -> None:
        report = self.old_report()
        rc, output = run(self.ws.argv("prune", "--older-than", "soon"))
        self.assertEqual(rc, 2)
        self.assertIn("12h, 30d or 2w", output.errtext)
        rc, output = run(self.ws.argv("prune", "--identity-file", "identity"))
        self.assertEqual(rc, 2)
        self.assertIn("--identity-file needs --archive", output.errtext)
        rc, output = run(self.ws.argv("prune", "--archive", str(self.ws.base / "missing.age")))
        self.assertEqual(rc, 2)
        self.assertIn("--identity-file", output.errtext)
        self.assertTrue(report.exists())

    def test_archive_is_verified_and_passed_to_prune(self) -> None:
        files = {"requests/req-1/objects.pack": {"sha256": "0" * 64, "size": 1}}
        with (
            mock.patch.object(cli.retention.archive, "verify_encrypted", return_value={"files": files}) as verify,
            mock.patch.object(cli.retention, "prune", wraps=cli.retention.prune) as prune,
        ):
            argv = self.ws.argv("prune", "--archive", "reviews.tar.age", "--identity-file", "identity")
            rc, output = run(argv)
        self.assertEqual(rc, 0, output.errtext)
        verify.assert_called_once_with(Path("reviews.tar.age"), Path("identity"))
        self.assertEqual(prune.call_args.kwargs["archive_files"], files)
        self.assertNotIn("No --archive", output.text)

    def test_a_failed_removal_exits_with_failure(self) -> None:
        self.old_report()
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("denied")):
            rc, output = run(self.ws.argv("prune"))
        self.assertEqual(rc, 1)
        self.assertIn("could not remove", output.text)

    def test_retry_and_add_refuse_expired_input(self) -> None:
        repo = self.ws.root / "projects/app"
        shutil.rmtree(repo / ".git")
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.email", "alice@example.com")
        git(repo, "config", "user.name", "alice-example")
        (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "base")
        store = RequestStore(self.ws.state)
        request, runs = store.create_with_runs(repo, "projects/app", base="HEAD", profiles=["team-a"])
        store.update_run(request["id"], runs[0]["id"], status="complete", docker_cleanup_confirmed=True)
        with cli.retention.file_lock(store.lock):
            store.expire_input(request["id"], "2026-01-01T00:00:00Z")
        with mock.patch.object(cli.docker, "active_context", return_value="active-ctx"):
            for args in (["retry", request["id"], runs[0]["id"]], ["add", request["id"], "--profile", "team-b"]):
                with self.subTest(args=args):
                    rc, output = run(self.ws.argv("request", *args))
                    self.assertEqual(rc, 2)
                    self.assertIn("expired and was pruned", output.errtext)
            rc, output = run(self.ws.argv("request", "show", request["id"], "--json"))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(output.text)["request"]["input_expired_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(len(store.runs(request["id"])), 1)

    def test_home_lists_the_prune_preview(self) -> None:
        rc, output = run([])
        self.assertEqual(rc, 0)
        self.assertIn("fluffle prune --dry-run", output.text)


class RequestOutputTests(unittest.TestCase):
    """Tables and JSON for saved requests, and reviews handed to a background worker."""

    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.enterContext(mock.patch.object(docker, "active_context", return_value="active-ctx"))
        self.repo = self.ws.root / "projects/app"
        git(self.repo, "init", "--template=")
        git(self.repo, "config", "user.email", "alice@example.com")
        git(self.repo, "config", "user.name", "alice-example")
        git(self.repo, "config", "core.hooksPath", str(self.ws.base / "disabled-hooks"))
        (self.repo / "tracked.txt").write_text("base\n", encoding="utf-8")
        git(self.repo, "add", "tracked.txt")
        git(self.repo, "commit", "-qm", "base")
        self.store = RequestStore(self.ws.state)

    def saved(self, *profiles: str, **options) -> tuple[dict, list[dict]]:
        return self.store.create_with_runs(
            self.repo, "projects/app", profiles=list(profiles), **{"base": "HEAD", **options}
        )

    def show(self, *args: str, width: int = 200) -> str:
        with mock.patch.object(cli, "console", cli.Console(width=width, color_system=None)):
            rc, cap = run(self.ws.argv("request", *args))
        self.assertEqual(rc, 0, cap.errtext)
        return cap.text

    def start(self, *extra: str) -> tuple[int, Captured]:
        argv = ("request", "start", "projects/app", "--base", "HEAD", "--profile", "team-a", "--detach", *extra)
        return run(self.ws.argv(*argv))

    def test_json_is_the_saved_record(self) -> None:
        request, _ = self.saved("team-a")
        runs = self.store.runs(request["id"])
        self.assertEqual(
            self.show("show", request["id"], "--json"),
            json.dumps({"request": request, "runs": runs}, sort_keys=True) + "\n",
        )
        self.assertEqual(self.show("list", "--json"), json.dumps([request], sort_keys=True) + "\n")

    def test_show_lists_attempts_with_reasons_and_retries(self) -> None:
        request, (first, _) = self.saved("team-a", "team-b")
        self.store.update_run(
            request["id"], first["id"], status="failure", reason="no [bold] output", docker_cleanup_confirmed=True
        )
        (retry,) = self.store.add_runs(request["id"], ["team-a"], retry_of=first["id"])
        text = self.show("show", request["id"])
        for expected in (request["id"], "projects/app", f"{request['base'][:12]}..{request['head'][:12]}"):
            self.assertIn(expected, text)
        self.assertRegex(text, rf"{first['id']} .*team-a .*failure .*no \[bold\] output")
        self.assertRegex(text, rf"{retry['id']} .*pending .*Retry of {first['id']}")
        self.assertNotIn("Saved input", text)

    def test_tables_show_control_characters_in_saved_text_as_escapes(self) -> None:
        request, (first, _) = self.saved("team-a", "team-b")
        record = self.store.records / request["id"] / "request.json"
        saved = json.loads(record.read_text(encoding="utf-8"))
        record.write_text(json.dumps({**saved, "repository": "projects/\x1b[2Japp"}), encoding="utf-8")
        self.store.update_run(
            request["id"], first["id"], profile="team-\x1b]0;x\x07a", reason="no\x1b[31m output\r", retry_of="r\x1bx"
        )
        for args in (("show", request["id"]), ("list",)):
            with self.subTest(args=args):
                text = self.show(*args)
                self.assertNotIn("\x1b", text)
                self.assertIn("projects/\\x1b[2Japp", text)
        text = self.show("show", request["id"])
        for expected in ("team-\\x1b]0;x\\x07a", "no\\x1b[31m output\\r", "Retry of r\\x1bx"):
            self.assertIn(expected, text)

    def test_show_escapes_a_run_id_and_refuses_damaged_attempts(self) -> None:
        request, (first,) = self.saved("team-a")
        path = self.store.records / request["id"] / "runs.json"
        path.write_text(json.dumps([{**first, "id": "run-\x1b[2Jx"}]), encoding="utf-8")
        text = self.show("show", request["id"])
        self.assertNotIn("\x1b", text)
        self.assertIn("run-\\x1b[2Jx", text)
        for damaged in (
            "[1]",
            "[null]",
            '[{"id": "run-x"}]',
            '[{"status": "complete"}]',
            "[",
            '{"id": 1}',
            "{}",
            "null",
        ):
            with self.subTest(damaged=damaged):
                path.write_text(damaged, encoding="utf-8")
                rc, cap = run(self.ws.argv("request", "show", request["id"]))
                self.assertEqual(rc, 2)
                self.assertIn(f"the saved attempts of request '{request['id']}' are damaged", cap.errtext)
                self.assertEqual(cap.text, "")
                self.assertRegex(self.show("list"), rf"{request['id']} .*unreadable")

    def test_a_date_outside_this_time_zone_is_shown_as_saved(self) -> None:
        request, _ = self.saved("team-a")
        path = self.store.records / request["id"] / "request.json"
        for stamp in ("0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"):  # one fails in every time zone
            path.write_text(json.dumps({**request, "created_at_utc": stamp}), encoding="utf-8")
            with self.subTest(stamp=stamp):
                self.assertIn(request["id"], self.show("list"))
                self.assertIn(request["id"], self.show("show", request["id"]))
        with mock.patch.object(cli, "datetime") as clock:
            clock.fromisoformat.return_value.astimezone.side_effect = OverflowError("date value out of range")
            self.assertEqual(cli._local_time(stamp), stamp)

    def test_the_logs_hint_is_not_highlighted(self) -> None:
        request, _ = self.saved("team-a")
        console = cli.Console(width=200, force_terminal=True, color_system="standard")
        with mock.patch.object(cli, "console", console):
            rc, cap = run(self.ws.argv("request", "show", request["id"]))
        self.assertEqual(rc, 0, cap.errtext)
        self.assertIn("Read an attempt with fluffle logs <run id>.", cap.text)

    def test_ids_stay_whole_on_a_narrow_terminal(self) -> None:
        request, (attempt,) = self.saved("team-a")
        self.store.update_run(request["id"], attempt["id"], profile="long-profile-name-" * 3, reason="why " * 30)
        for width in (60, 80):
            with self.subTest(width=width):
                self.assertIn(attempt["id"], self.show("show", request["id"], width=width))
                self.assertIn(request["id"], self.show("list", width=width))

    def test_show_describes_local_edits_expired_input_and_no_attempts(self) -> None:
        (self.repo / "new.txt").write_text("new\n", encoding="utf-8")
        request, _ = self.saved(local=True, include_untracked=True)
        with cli.retention.file_lock(self.store.lock):
            self.store.expire_input(request["id"], "2026-01-01T00:00:00Z")
        text = self.show("show", request["id"])
        self.assertIn(f"local edits and new files on {request['head'][:12]}", text)
        self.assertIn("cannot be reviewed again", text)
        self.assertRegex(self.show("list"), rf"{request['id']} .*none; input expired")
        self.assertIn("No attempts yet", text)
        request, _ = self.saved(local=True)
        self.assertIn(f"local edits on {request['head'][:12]}", self.show("show", request["id"]))
        self.assertNotRegex(self.show("list"), rf"{request['id']} .*expired")

    def test_list_counts_attempts_and_survives_a_damaged_attempt_record(self) -> None:
        self.assertIn("No review requests yet", self.show("list"))
        counted, (first, second, _) = self.saved("team-a", "team-b", "team-c")
        for attempt in (first, second):
            self.store.update_run(counted["id"], attempt["id"], status="complete")
        empty, _ = self.saved()
        damaged, _ = self.saved("team-a")
        (self.store.records / damaged["id"] / "runs.json").write_text("[1", encoding="utf-8")
        text = self.show("list")
        self.assertRegex(text, rf"{counted['id']} .*projects/app .*2 complete, 1 pending")
        self.assertRegex(text, rf"{empty['id']} .*none")
        self.assertRegex(text, rf"{damaged['id']} .*unreadable")

    def test_an_impossible_process_id_or_nesting_is_reported_as_damage(self) -> None:
        request, (attempt,) = self.saved("team-a")
        path = self.store.records / request["id"] / "runs.json"
        records = [json.dumps([{**attempt, "status": "pending", "launch_pid": 2**70}]), "[" * 100_000]
        # Windows reports a process ID it cannot represent in its own way, so make the refusal the same everywhere.
        with mock.patch.object(cli.grouped, "pid_alive", side_effect=OverflowError("process ID is too large")):
            for text in records:
                with self.subTest(text=text[:20]):
                    path.write_text(text, encoding="utf-8")
                    rc, cap = run(self.ws.argv("request", "show", request["id"]))
                    self.assertEqual(rc, 2)
                    self.assertIn(f"the saved attempts of request '{request['id']}' are damaged", cap.errtext)
                    self.assertRegex(self.show("list"), rf"{request['id']} .*unreadable")

    def test_help_explains_base_and_profile(self) -> None:
        for action, expected in (
            ("start", ("branch, tag or commit to compare HEAD with", "repeat it for several profiles", "--detach")),
            ("add", ("configured profile that reviews the saved change",)),
        ):
            with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
                cli.main(["request", action, "--help"])
            text = " ".join(output.getvalue().split())
            for phrase in expected:
                with self.subTest(action=action, phrase=phrase):
                    self.assertIn(phrase, text)

    def test_detach_hands_the_attempts_to_a_real_worker_that_records_its_result(self) -> None:
        real_spawn = dashboard.spawn

        def spawn(argv, log_dir, **options):
            # Only the worker loses PATH, so it cannot find docker and records that failure.
            with mock.patch.dict(os.environ, {"PATH": str(self.ws.base / "no-programs")}):
                launch = real_spawn(argv, log_dir, **options)
            self.addCleanup(dashboard._LAUNCHES.pop, launch, None)
            return launch

        with (
            mock.patch.object(dashboard, "spawn", side_effect=spawn) as launched,
            mock.patch.object(cli.grouped.GroupedReviews, "execute") as execute,
        ):
            rc, cap = self.start("--profile", "team-b", "--wait")
        self.assertEqual(rc, 0, cap.errtext)
        execute.assert_not_called()
        saved = json.loads(cap.text)
        request_id, run_ids = saved["request"]["id"], [row["id"] for row in saved["runs"]]
        argv = launched.call_args.args[0]
        self.assertEqual(argv[-6:], ["_execute", request_id, *run_ids, "--await-launch", "--wait"])
        self.assertIn("-P", argv)
        # The printed commands keep the settings, state and Docker context, so they work when pasted.
        for action in ("show", "stop"):
            command = ["fluffle", *self.ws.argv("--docker-context", "active-ctx", "request", action, request_id)]
            self.assertIn(" ".join(_shell_quote(part) for part in command), cap.errtext)
        log_path, worker = next(reversed(dashboard._LAUNCHES.values()))
        # The printed attempts name the worker that owns them, not this command.
        self.assertEqual([row["launch_pid"] for row in saved["runs"]], [worker.pid, worker.pid])
        self.assertEqual(worker.wait(timeout=180), 1, log_path.read_text(encoding="utf-8"))
        for row in self.store.runs(request_id):
            self.assertEqual((row["status"], row["launch_pid"]), ("failure", worker.pid), row)

    def test_a_detached_attempt_can_be_stopped_and_recovered(self) -> None:
        def handoff(_argv, _log_dir, *, on_start):
            on_start(os.getpid())

        with mock.patch.object(dashboard, "spawn", side_effect=handoff):
            _, cap = self.start()
        saved = json.loads(cap.text)
        request_id, run_id = saved["request"]["id"], saved["runs"][0]["id"]
        with mock.patch.object(cli.grouped, "pid_alive", return_value=False):
            text = self.show("show", request_id)
            self.assertRegex(text, rf"{run_id} .*worker exited .*Retry this attempt")
            self.assertIn("1 worker exited", self.show("list"))
            with mock.patch.object(cli.grouped.GroupedReviews, "execute", return_value=0):
                rc, cap = run(self.ws.argv("request", "retry", request_id, run_id))
        self.assertEqual(rc, 0, cap.errtext)
        (retry,) = json.loads(cap.text)
        rc, cap = run(self.ws.argv("request", "stop", request_id))
        self.assertEqual(json.loads(cap.text)[retry["id"]]["status"], "stopped")
        self.assertEqual([row["status"] for row in self.store.runs(request_id)], ["failure", "stopped"])

    def test_a_failed_launch_settles_the_attempts_and_exits_with_failure(self) -> None:
        with mock.patch.object(dashboard, "spawn", side_effect=OSError("no processes left")):
            rc, cap = self.start()
        self.assertEqual(rc, 1)
        self.assertIn("Could not launch the review worker. Retry the attempt. (no processes left)", cap.errtext)
        printed = json.loads(cap.text)
        (row,) = self.store.runs(printed["request"]["id"])
        self.assertEqual(row["status"], "failure")
        self.assertIn("Could not launch the review worker", row["reason"])
        self.assertEqual(printed["runs"], [row])

    def test_an_unreadable_record_during_the_handoff_is_a_launch_failure(self) -> None:
        def handoff(_argv, _log_dir, *, on_start):
            self.enterContext(mock.patch.object(RequestStore, "runs", side_effect=ValueError("damaged")))
            raise ValueError("damaged record")

        with mock.patch.object(dashboard, "spawn", side_effect=handoff):
            rc, cap = self.start()
        self.assertEqual(rc, 1)
        # The attempt could not be settled, so it is still pending. Stop settles it even if its owner seems alive.
        saved = json.loads(cap.text)
        command = [
            "fluffle",
            *self.ws.argv("--docker-context", "active-ctx", "request", "stop", saved["request"]["id"]),
        ]
        self.assertIn("Could not launch the review worker or save that. Stop the attempts, then retry: ", cap.errtext)
        self.assertIn(" ".join(_shell_quote(part) for part in command) + " (damaged record)", cap.errtext)
        self.assertEqual(len(saved["runs"]), 1)

    def test_a_worker_that_dies_during_the_handoff_settles_its_attempts(self) -> None:
        worker = 2**22 + 1  # above the largest process ID, so it is not running

        def broken_handoff(_argv, _log_dir, *, on_start):
            on_start(worker)
            raise BrokenPipeError("pipe\x1b[2J closed")

        with (
            mock.patch.object(dashboard, "spawn", side_effect=broken_handoff),
            mock.patch.object(cli.grouped, "pid_alive", return_value=False),
        ):
            rc, cap = self.start()
        self.assertEqual(rc, 1)
        self.assertIn("(pipe\\x1b[2J closed)", cap.errtext)
        (row,) = json.loads(cap.text)["runs"]
        self.assertEqual((row["status"], row["launch_pid"]), ("failure", worker))

    def test_the_printed_attempts_name_the_worker_even_when_they_cannot_be_read_back(self) -> None:
        def handoff(_argv, _log_dir, *, on_start):
            on_start(os.getppid())
            self.enterContext(mock.patch.object(RequestStore, "runs", side_effect=OSError("disk gone")))

        with mock.patch.object(dashboard, "spawn", side_effect=handoff):
            rc, cap = self.start()
        self.assertEqual(rc, 0, cap.errtext)
        self.assertEqual(json.loads(cap.text)["runs"][0]["launch_pid"], os.getppid())

    def test_a_failed_launch_says_so_even_when_its_attempts_cannot_be_settled(self) -> None:
        def unreadable_records(*_args, **_options):
            self.enterContext(mock.patch.object(RequestStore, "runs", side_effect=OSError("disk gone")))
            raise OSError("no processes left")

        with mock.patch.object(dashboard, "spawn", side_effect=unreadable_records):
            rc, cap = self.start()
        self.assertEqual(rc, 1)
        self.assertIn("Could not launch the review worker or save that. Stop the attempts, then retry: ", cap.errtext)
        self.assertEqual(json.loads(cap.text)["runs"][0]["status"], "pending")


class PathLookupTests(unittest.TestCase):
    """Every repository argument is taken as-is if absolute, else from here if it exists, else from the root."""

    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.repo = self.ws.root / "projects/app"
        self.mount = f"type=bind,source={self.repo},target=/repo"
        # The workspace's base folder holds the root, so running from there is running from outside it.
        self.enterContext(contextlib.chdir(self.ws.base))

    def test_review_takes_a_root_relative_path_from_outside_the_root(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0) as launch,
        ):
            rc, cap = run(self.ws.argv("review", "projects/app"))
        self.assertEqual(rc, 0, cap.errtext)
        self.assertTrue(any(part.startswith(self.mount) for part in launch.call_args.args[0]))

    def test_batch_takes_root_relative_job_paths_from_outside_the_root(self) -> None:
        jobs = self.ws.base / "jobs.txt"
        jobs.write_text("projects/app\n", encoding="utf-8")
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0) as launch,
        ):
            rc, cap = run(self.ws.argv("batch", str(jobs)))
        self.assertEqual(rc, 0, cap.errtext)
        self.assertTrue(any(part.startswith(self.mount) for part in launch.call_args.args[0]))

    def test_request_start_takes_a_root_relative_path_from_outside_the_root(self) -> None:
        with (
            mock.patch.object(cli.docker, "active_context", return_value="active-ctx"),
            mock.patch.object(cli.grouped, "GroupedReviews") as factory,
        ):
            factory.return_value.create.return_value = ({"id": "req-saved"}, [])
            factory.return_value.execute.return_value = 0
            rc, cap = run(self.ws.argv("request", "start", "projects/app", "--base", "HEAD", "--profile", "team-a"))
        self.assertEqual(rc, 0, cap.errtext)
        self.assertEqual(factory.return_value.create.call_args.args[0], str(self.repo))

    def test_add_takes_a_root_relative_path_from_outside_the_root(self) -> None:
        rc, cap = run(self.ws.argv("add", "projects/app"))
        self.assertEqual(rc, 0, cap.errtext)
        self.assertIn("Already onboarded", cap.text)

    def test_upstream_takes_a_root_relative_path_from_outside_the_root(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0) as launch,
        ):
            rc, cap = run(self.ws.argv("upstream", "--repo", "projects/app", "team-a", "--", "code", "show"))
        self.assertEqual(rc, 0, cap.errtext)
        self.assertTrue(any(part.startswith(self.mount) for part in launch.call_args.args[0]))

    def test_a_folder_here_wins_over_the_root_and_must_still_be_inside_it(self) -> None:
        self.ws.add_repo("../projects/app")  # the same relative path, but under the current directory
        for argv in (("review", "projects/app"), ("add", "projects/app")):
            with self.subTest(command=argv[0]):
                rc, cap = run(self.ws.argv(*argv))
                self.assertEqual(rc, 2)
                self.assertIn("root", cap.errtext)


class GreptileCommandTests(unittest.TestCase):
    def test_preview_is_offline_and_post_targets_only_the_named_open_pr(self) -> None:
        ws = Workspace(self)
        slug = "alice-example/app"
        args = ws.argv("greptile", slug, "7")
        pull = {"state": "open", "url": f"https://github.com/{slug}/pull/7"}
        with mock.patch.object(onboard, "_gh") as gh:
            rc, output = run(args)
            self.assertEqual(rc, cli.EXIT_OK)
            self.assertIn("Would post @greptileai", output.text)
            for target, number in (("alice-example/..", "7"), ("alice-example/app?x", "7"), (slug, "0")):
                self.assertEqual(run(ws.argv("greptile", target, number, "--post"))[0], cli.EXIT_USAGE)
            gh.assert_not_called()
            for answer in (
                "",
                "null",
                "<html>",
                json.dumps(pull | {"state": "closed"}),
                json.dumps(pull | {"url": "elsewhere"}),
            ):
                gh.reset_mock()
                gh.return_value = answer
                self.assertEqual(run([*args, "--post"])[0], cli.EXIT_USAGE)
                self.assertEqual(gh.call_count, 1)
                self.assertEqual(gh.call_args.args[0][3], f"repos/{slug}/pulls/7")
            gh.side_effect = [json.dumps(pull), "", json.dumps(pull), onboard.GhError("timed out")]
            rc, output = run([*args, "--post"])
            self.assertEqual(rc, cli.EXIT_OK)
            self.assertIn("Posted @greptileai", output.text)
            self.assertEqual(
                gh.call_args.args[0],
                [
                    "api",
                    "--hostname",
                    "github.com",
                    "--method",
                    "POST",
                    f"repos/{slug}/issues/7/comments",
                    "--raw-field",
                    "body=@greptileai",
                    "--silent",
                ],
            )
            rc, output = run([*args, "--post"])
            self.assertEqual(rc, cli.EXIT_USAGE)
            self.assertIn("before retrying", output.errtext)


if __name__ == "__main__":
    unittest.main()

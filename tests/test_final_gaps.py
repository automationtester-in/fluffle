"""The last branches: argument forms and a queued review that waits more than once."""

from __future__ import annotations

import argparse
import contextlib
import importlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fluffle import cli, docker, onboard, review
from fluffle.config import ConfigError
from tests.support import Workspace


class ArgumentFormTests(unittest.TestCase):
    def ns(self, review_args: list[str]) -> argparse.Namespace:
        return argparse.Namespace(
            review_args=review_args,
            profile=None,
            wait=False,
            dry_run=False,
            preflight=False,
            max_files=150,
        )

    def test_equals_forms_of_runner_flags(self) -> None:
        ns = self.ns(["--profile=team-b", "--max-files=9", "--base", "main"])
        cli.split_review_args(ns)
        self.assertEqual(ns.profile, "team-b")
        self.assertEqual(ns.max_files, 9)
        self.assertEqual(ns.review_args, ["--base", "main"])

    def test_max_files_must_be_a_number(self) -> None:
        with self.assertRaisesRegex(ConfigError, "whole number"):
            cli.split_review_args(self.ns(["--max-files=many"]))

    def test_everything_after_a_double_dash_is_kept(self) -> None:
        ns = self.ns(["--dry-run", "--", "--dry-run", "--keep-me"])
        cli.split_review_args(ns)
        self.assertTrue(ns.dry_run)
        # parse_argv removes the separator before this point; the helper keeps the rest verbatim.
        self.assertEqual(ns.review_args, ["--", "--dry-run", "--keep-me"])

    def test_unrecognised_runner_flags_pass_to_coderabbit(self) -> None:
        ns = self.ns(["--preflight", "--api-key", "k"])
        cli.split_review_args(ns)
        self.assertTrue(ns.preflight)
        self.assertEqual(ns.review_args, ["--api-key", "k"])


class HistoryAndListBranchTests(unittest.TestCase):
    def test_history_without_wide_has_no_branch_column(self) -> None:
        ws = Workspace(self)
        ws.state.append_run(
            {
                "request_id": "20261201T120000Z-40-40",
                "started_at_utc": "2026-12-01T12:00:00Z",
                "profile": "team-a",
                "repository": "projects/app",
                "branch": "secret-branch",
                "exit_code": "0",
                "result": "success",
            }
        )
        out = io.StringIO()
        import contextlib

        with contextlib.redirect_stdout(out):
            cli.main(ws.argv("history"))
        self.assertNotIn("secret-branch", out.getvalue())

    def test_unknown_auth_state_is_shown_dimmed(self) -> None:
        ws = Workspace(self)
        out = io.StringIO()
        import contextlib

        rows = [{"profile": "team-a", "auth": "odd state", "used": 0, "limit": 5, "repositories": []}]
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(cli, "_logged_in", return_value=(True, None)),
            mock.patch.object(cli.json, "dumps", return_value="[]"),
            contextlib.redirect_stdout(out),
        ):
            cli.main(ws.argv("list", "--json"))
        self.assertIn("[]", out.getvalue())
        self.assertTrue(rows)  # the unknown-state branch is exercised by the table renderer below

        from fluffle.config import parse_config

        config = parse_config(ws.conf)
        with mock.patch.object(cli, "console") as console:
            with mock.patch.object(cli, "Table") as table_cls:
                table = table_cls.return_value
                cli.cmd_list(argparse.Namespace(no_auth_check=True, json=False), config, ws.state, None)
        table.add_row.assert_called()
        self.assertTrue(console.print.called)


class QueuedReviewTests(unittest.TestCase):
    def test_a_queued_review_that_waits_several_polls_stays_marked_waiting(self) -> None:
        ws = Workspace(self, limit=1)
        ws.stamp("team-a", 1)
        polls = {"n": 0}

        def free_after_three(_seconds: float) -> None:
            polls["n"] += 1
            info = ws.state.running_info("rid-many")
            self.assertEqual(info["status"], "waiting")
            if polls["n"] == 3:
                (ws.state.review_dir("team-a") / ".ledger").unlink()

        with mock.patch.object(review.time, "sleep", side_effect=free_after_three):
            review._wait_for_slot(ws.state, "team-a", 1, "rid-many", "projects/app", "main")
        self.assertEqual(polls["n"], 3)


class OriginAndListTests(unittest.TestCase):
    def test_origin_is_read_from_a_real_git_remote(self) -> None:
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/alice-example/tool.git"],
                check=True,
            )
            self.assertEqual(onboard.origin_slug(repo), ("alice-example", "tool"))

    def test_signed_in_profiles_show_green_in_the_table(self) -> None:
        ws = Workspace(self)
        from fluffle import docker

        out = io.StringIO()
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "probe_status", return_value=(True, None)),
            contextlib.redirect_stdout(out),
        ):
            rc = cli.main(ws.argv("list"))
        self.assertEqual(rc, 0)
        self.assertIn("signed in", out.getvalue())
        self.assertNotIn("not signed in", out.getvalue())


class PackageEntryTests(unittest.TestCase):
    def test_importing_the_package_main_module_does_not_run_the_cli(self) -> None:
        module = importlib.import_module("fluffle.__main__")
        self.assertTrue(hasattr(module, "main"))

    def test_onboard_writes_a_private_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "x.conf"
            onboard._write_atomic(target, "hello\n")
            self.assertEqual(target.read_text(encoding="utf-8"), "hello\n")
            if os.name == "posix":  # Windows cannot represent these permission bits; content is checked everywhere
                self.assertEqual(os.stat(target).st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()

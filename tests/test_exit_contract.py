"""Verify exit codes through each public review command."""

from __future__ import annotations

import json
import shlex
import unittest
from pathlib import Path
from unittest.mock import patch

from fluffle import cli, docker, grouped, review
from tests.support import Workspace
from tests.test_cli_commands import run
from tests.test_request_store import git

# Scenario, runner responses, expected command status.
REVIEW_OUTCOMES = (
    ("success", (0,), 0),
    ("review failure", (1,), 1),
    ("bad runner input", (64,), 64),
    ("local slot refusal", (75,), 75),
    ("provider plan limit", (76,), 76),
    ("HEAD moved", (77,), 77),
    ("not signed in", (78,), 78),
    ("interrupted", (130,), 130),
    ("other runner status", (91,), 91),
    ("local slot refusal with --wait", (75, 0), 0),
)
USAGE_ERROR = 2


class ExitContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workspace = Workspace(self)
        repo = self.workspace.root / "projects/app"
        self.repo = str(repo)
        self.job = shlex.quote(self.repo)
        git(repo, "init", "--template=")
        git(repo, "config", "user.email", "alice@example.com")
        git(repo, "config", "user.name", "alice-example")
        git(repo, "config", "core.hooksPath", str(self.workspace.base / "disabled-hooks"))
        git(repo, "commit", "--allow-empty", "-qm", "base")
        self.jobs = self.workspace.base / "jobs.txt"
        self.jobs.write_text(f"{self.job}\n", encoding="utf-8")
        for patcher in (
            patch.object(docker, "active_context", return_value="active-ctx"),
            patch.object(docker, "build_image"),
            patch.object(docker, "pin_target", side_effect=lambda _, *args: docker.target_for_attempt(*args)),
            patch.object(docker, "daemon_id", return_value="daemon-a"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_commands_preserve_runner_outcomes(self) -> None:
        commands = (
            ("review", self.repo),
            ("batch", str(self.jobs)),
            ("request", "start", "projects/app", "--base", "HEAD", "--profile", "team-a"),
        )
        for command in commands:
            for scenario, runner_codes, expected in REVIEW_OUTCOMES:
                with self.subTest(command=command[0], scenario=scenario):
                    responses = iter(runner_codes)

                    def container(_cmd, *, log_path, responses=responses, **_options):
                        code = next(responses)
                        if code == 0:
                            event = {"type": "complete", "status": "review_completed"}
                            log_path.write_text(json.dumps(event) + "\n", encoding="utf-8")
                        return code

                    flags = ("--wait",) if len(runner_codes) > 1 else ()
                    with (
                        patch.object(docker, "run_container", side_effect=container) as runner,
                        patch.object(review, "_poll_for_slot") as poll,
                    ):
                        code, output = run(self.workspace.argv(*command, *flags))
                    self.assertEqual(code, expected, output.errtext)
                    self.assertEqual(runner.call_count, len(runner_codes))
                    self.assertEqual(poll.call_count, len(runner_codes) - 1)

    def test_usage_errors_stop_before_runner_dispatch(self) -> None:
        self.jobs.write_text(f"{self.job} --profile unknown\n", encoding="utf-8")
        commands = (
            ("review", self.repo, "--profile", "unknown"),
            ("batch", str(self.jobs)),
            ("request", "start", "projects/app", "--base", "HEAD", "--profile", "unknown"),
        )
        with patch.object(docker, "run_container") as runner:
            for command in commands:
                with self.subTest(command=command[0]):
                    self.assertEqual(run(self.workspace.argv(*command))[0], USAGE_ERROR)
        runner.assert_not_called()

    def test_a_detached_request_reports_the_handoff_and_not_the_review(self) -> None:
        command = ("request", "start", self.repo, "--base", "HEAD", "--detach", "--profile")
        for profile, launch, expected in (("team-a", None, 0), ("team-a", OSError("no"), 1), ("unknown", None, 2)):
            with (
                self.subTest(expected=expected),
                patch.object(cli.dashboard, "spawn", side_effect=launch) as spawn,
                patch.object(docker, "run_container") as runner,
            ):
                code, output = run(self.workspace.argv(*command, profile))
                self.assertEqual(code, expected, output.errtext)
                self.assertEqual(spawn.called, expected != USAGE_ERROR)
                runner.assert_not_called()

    def test_batch_and_request_exit_code_precedence(self) -> None:
        self.jobs.write_text(f"{self.job}\n{self.job}\n", encoding="utf-8")
        commands = (
            (("batch", str(self.jobs), "--jobs", "1"), review),
            (("request", "start", self.repo, "--base", "HEAD", "--profile", "team-a", "--profile", "team-b"), grouped),
        )
        for command, module in commands:
            for outcomes, expected in (((64, 76), 76), ((78, 77), 78), ((130, 143), 130)):
                with self.subTest(command=command[0], outcomes=outcomes):
                    with patch.object(module, "run_review", side_effect=outcomes):
                        code, output = run(self.workspace.argv(*command))
                    self.assertEqual(code, expected, output.errtext)


class ExitCodeDocumentationTests(unittest.TestCase):
    def test_documented_exit_codes_match_the_review_contract(self) -> None:
        root = Path(__file__).resolve().parents[1]
        codes = {expected for _, _, expected in REVIEW_OUTCOMES} - {91}
        codes.add(USAGE_ERROR)
        tables = []
        for path in ("README.md", "docs/ARCHITECTURE.md", "docs/FEATURES.md"):
            with self.subTest(path=path):
                text = (root / path).read_text(encoding="utf-8")
                section = text.split(" Exit codes\n", 1)[1].split("\n##", 1)[0]
                rows = [line for line in section.splitlines() if line.startswith("|")]
                self.assertEqual({int(row.split("|")[1]) for row in rows[2:]}, codes)
                tables.append(rows)
        self.assertEqual(tables[0], tables[1])
        self.assertEqual(tables[0], tables[2])

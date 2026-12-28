"""CodeRabbit's own plan limit: detection, the refunded slot, and how it is shown."""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from fluffle import cli, docker, review
from fluffle import state as state_module
from tests.support import Workspace
from tests.test_review_docker import Fixture

RATE_LIMIT_EVENT = json.dumps(
    {
        "type": "error",
        "errorType": "rate_limit",
        "message": "Rate limit exceeded",
        "metadata": {
            "waitTime": "41 minutes",
            "policyGuidance": "**Limit details:** You’ve used all 3 included reviews currently available.",
        },
    }
).replace("You\\u2019ve used", "You've used")


class RateLimitParsingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)

    def write(self, text: str) -> Path:
        path = self.ws.base / "report.txt"
        path.write_text(text, encoding="utf-8")
        return path

    def test_wait_text_is_converted_to_seconds(self) -> None:
        self.assertEqual(review._wait_seconds("41 minutes"), 41 * 60)
        self.assertEqual(review._wait_seconds("1 hour 5 minutes"), 3900)
        self.assertEqual(review._wait_seconds("2 days, 30 seconds"), 2 * 86400 + 30)
        self.assertIsNone(review._wait_seconds("soon"))

    def test_agent_event_gives_the_wait_and_included_reviews(self) -> None:
        path = self.write("Review head: abc\nnot json {\n{broken\n" + RATE_LIMIT_EVENT + "\n")
        self.assertEqual(review.rate_limit_details(path), (41 * 60, 3))

    def test_plain_text_output_and_missing_details(self) -> None:
        path = self.write("Rate limit exceeded. Please try again in 12 minutes.\n")
        self.assertEqual(review.rate_limit_details(path), (720, None))
        other = self.write('{"type": "error", "errorType": "network"}\n{"type": "status", "metadata": "x"}\n')
        self.assertEqual(review.rate_limit_details(other), (None, None))
        self.assertEqual(review.rate_limit_details(self.ws.base / "missing.txt"), (None, None))

    def test_provider_limit_round_trip_and_unreadable_values(self) -> None:
        state = self.ws.state
        self.assertIsNone(state.provider_limit("team-a"))
        state.record_provider_limit("team-a", 1000.0, 3)
        self.assertEqual(
            {k: v for k, v in state.provider_limit("team-a").items() if k != "seen_at"},
            {"reset_at": 1000.0, "included": 3},
        )
        state.provider_limit_path("team-a").write_text("[1]", encoding="utf-8")
        self.assertIsNone(state.provider_limit("team-a"))
        with (
            mock.patch("fluffle.state.os.replace", side_effect=OSError("read-only")),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            state.record_provider_limit("team-a", None, None)
        self.assertIn("could not save CodeRabbit's limit for team-a", err.getvalue())
        self.assertEqual(list(state.review_dir("team-a").glob(".*.tmp")), [])

    @unittest.skipIf(os.name == "nt", "Windows does not replace a file that is open")
    def test_a_ledger_replaced_while_it_is_opened_is_read_again(self) -> None:
        ledger = self.ws.state.review_dir("team-a") / ".ledger"
        ledger.write_text("100 run\n", encoding="utf-8")
        fresh = ledger.with_name("fresh")
        fresh.write_text("100 run\n200 run\n", encoding="utf-8")
        opener = state_module._open_without_links

        def replaced(path: str, flags: int) -> int:
            if fresh.exists():
                fresh.replace(ledger)
            return opener(path, flags)

        with mock.patch.object(state_module, "_open_without_links", side_effect=replaced):
            self.assertEqual(self.ws.state.ledger_stamps("team-a"), [100, 200])

    @unittest.skipIf(os.name == "nt", "links on Windows need extra rights")
    def test_links_left_in_the_report_folder_reach_no_other_file(self) -> None:
        state = self.ws.state
        other = self.ws.base / "other.json"
        other.write_text('{"included": 7}', encoding="utf-8")
        path = state.provider_limit_path("team-a")
        path.with_suffix(".tmp").symlink_to(other)
        path.symlink_to(other)
        self.assertIsNone(state.provider_limit("team-a"))
        state.record_provider_limit("team-a", 1000.0, 3)
        self.assertEqual(state.provider_limit("team-a")["included"], 3)
        self.assertEqual(other.read_text(encoding="utf-8"), '{"included": 7}')
        other.write_text("9999999999 run\n", encoding="utf-8")
        (state.review_dir("team-a") / ".ledger").symlink_to(other)
        self.assertEqual(state.ledger_stamps("team-a"), [])


class RateLimitedReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = Fixture(self)

    def run_review(self, report: str | None) -> tuple[int, str]:
        def fake_run(cmd: list[str], log_path: object = None, on_abort: object = None) -> int:
            if report is not None:
                (self.fx.state.review_dir("team-a") / "LIMIT.txt").write_text(report, encoding="utf-8")
            return review.EXIT_RATE_LIMITED

        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", side_effect=fake_run),
            mock.patch.object(review, "make_request_id", return_value="LIMIT"),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            rc = review.run_review(
                self.fx.config,
                self.fx.state,
                repo_arg=str(self.fx.repo),
                profile_override=None,
                wait=False,
                dry_run=False,
                max_files=150,
                review_args=["--agent"],
                docker_context=None,
                source_dir=self.fx.source,
                image="img",
            )
        return rc, err.getvalue()

    def test_rate_limited_review_is_recorded_with_its_reset_time(self) -> None:
        before = time.time()
        rc, err = self.run_review(RATE_LIMIT_EVENT + "\n")
        self.assertEqual(rc, review.EXIT_RATE_LIMITED)
        (row,) = self.fx.state.read_runs()
        self.assertEqual(row["result"], "rate_limited")
        limit = self.fx.state.provider_limit("team-a")
        self.assertEqual(limit["included"], 3)
        self.assertGreaterEqual(limit["reset_at"], before + 41 * 60)
        self.assertIn("No Fluffle slot was used", err)
        self.assertIn("It resets at", err)

    def test_rate_limit_without_a_saved_report_has_no_reset_time(self) -> None:
        rc, err = self.run_review(None)
        self.assertEqual(rc, review.EXIT_RATE_LIMITED)
        self.assertIsNone(self.fx.state.provider_limit("team-a")["reset_at"])
        self.assertNotIn("It resets at", err)

    @unittest.skipIf(os.name == "nt", "runner lock helper uses POSIX fcntl; CI runs this test on Linux")
    def test_entrypoint_refunds_provider_refusal_but_charges_admitted_review(self) -> None:
        root = self.fx.base / "entrypoint-fixture"
        reviews = root / "reviews"
        repo = root / "repo"
        auth_home = root / "auth-home"
        fake_bin = root / "bin"
        for directory in (reviews, repo, auth_home, fake_bin):
            directory.mkdir(parents=True, exist_ok=True)
        script = root / "entrypoint.sh"
        content = (Path(__file__).parents[1] / "src/fluffle/image/entrypoint.sh").read_text(encoding="utf-8")
        for original, replacement in (
            ("/reviews", str(reviews)),
            ("/repo", str(repo)),
            ("/auth-home", str(auth_home)),
            ("/tmp/coderabbit-home", str(root / "coderabbit-home")),
        ):
            content = content.replace(original, replacement)
        script.write_text(content, encoding="utf-8")
        (repo / "tracked.txt").write_text("fixture\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "add",
                "tracked.txt",
            ],
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-q",
                "-m",
                "base",
            ],
            check=True,
        )
        coderabbit = fake_bin / "coderabbit"
        coderabbit.write_text(
            "#!/bin/sh\n"
            'if [ "${1:-}" = auth ]; then exit 0; fi\n'
            'if [ "${1:-}" = --version ]; then echo fixture; exit 0; fi\n'
            'if [ "${1:-}" = review ] && [ -n "${INVOCATIONS:-}" ]; then echo "$REQUEST_ID" >> "$INVOCATIONS"; fi\n'
            'if [ "${1:-}" = review ] && [ "${FAKE_RATE_LIMIT:-0}" = 1 ]; then\n'
            '  if [ -n "${RELEASE_FIRST:-}" ]; then while [ ! -e "$RELEASE_FIRST" ]; do sleep 0.01; done;\n'
            "  else sleep 1; fi\n"
            '  printf \'%s\\n\' \'{"type":"error","errorType":"rate_limit"}\'\n'
            "  exit 1\n"
            "fi\n"
            'if [ "${1:-}" = review ] && [ "${FAKE_PARTIAL_RATE_LIMIT:-0}" = 1 ]; then\n'
            '  printf \'%s\\n\' \'{"type":"finding"}\' \'{"type":"error","errorType":"rate_limit"}\'\n'
            "  exit 1\n"
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        coderabbit.chmod(0o700)
        flock = fake_bin / "flock"
        flock.write_text(
            f"#!{sys.executable}\n"
            "import fcntl, sys\n"
            "fcntl.flock(9, fcntl.LOCK_UN if '-u' in sys.argv else fcntl.LOCK_EX)\n",
            encoding="utf-8",
        )
        flock.chmod(0o700)
        move = fake_bin / "mv"
        move.write_text(
            "#!/bin/sh\n"
            'if [ "${1:-}" = -fT ]; then shift; fi\n'
            'if [ "${1:-}" = -- ]; then shift; fi\n'
            'exec /bin/mv "$@"\n',
            encoding="utf-8",
        )
        move.chmod(0o700)
        # macOS has no coreutils timeout; the runner image does.
        timeout = fake_bin / "timeout"
        timeout.write_text('#!/bin/sh\nshift\nexec "$@"\n', encoding="utf-8")
        timeout.chmod(0o700)
        invocations = root / "provider-invocations"
        env = {
            **{key: value for key, value in os.environ.items() if key != "RELEASE_FIRST"},
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
            "REQUEST_ID": "fixture-run",
            "INVOCATIONS": str(invocations),
            "REVIEWS_PER_HOUR": "5",
            "FAKE_RATE_LIMIT": "0",
            "FAKE_PARTIAL_RATE_LIMIT": "0",
        }
        moved = subprocess.run(
            ["bash", str(script), "review", "--agent"],
            env={**env, "FLUFFLE_PINNED_HEAD": "deadbeef"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(moved.returncode, 77, moved.stderr)
        self.assertEqual((reviews / ".ledger").read_text(encoding="utf-8"), "")
        self.assertFalse(invocations.exists())
        refused = subprocess.run(
            ["bash", str(script), "review", "--agent"],
            env={**env, "FAKE_RATE_LIMIT": "1"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(refused.returncode, 76, refused.stderr)
        ledger = reviews / ".ledger"
        self.assertEqual(ledger.read_text(encoding="utf-8"), "")
        admitted = subprocess.run(
            ["bash", str(script), "review", "--agent"],
            env={**env, "FAKE_RATE_LIMIT": "0"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(admitted.returncode, 0, admitted.stderr)
        self.assertEqual(len(ledger.read_text(encoding="utf-8").splitlines()), 1)
        over_target = subprocess.run(
            ["bash", str(script), "review", "--agent"],
            env={
                **env,
                "REQUEST_ID": "over-target",
                "REVIEWS_PER_HOUR": "1",
                "FLUFFLE_ADVISORY_LIMIT": "1",
                "FAKE_RATE_LIMIT": "1",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(over_target.returncode, 76, over_target.stderr)
        self.assertIn("Asking CodeRabbit to review anyway", over_target.stderr)
        self.assertIn("over-target", invocations.read_text(encoding="utf-8").splitlines())
        self.assertEqual(len(ledger.read_text(encoding="utf-8").splitlines()), 1)
        partial = subprocess.run(
            ["bash", str(script), "review", "--agent"],
            env={**env, "REQUEST_ID": "partial-run", "FAKE_PARTIAL_RATE_LIMIT": "1"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(partial.returncode, 1, partial.stderr)
        self.assertEqual(len(ledger.read_text(encoding="utf-8").splitlines()), 2)

        ledger.write_text("", encoding="utf-8")
        invocations.write_text("", encoding="utf-8")
        release_first = root / "release-first"
        first = subprocess.Popen(
            ["bash", str(script), "review", "--agent"],
            env={
                **env,
                "REQUEST_ID": "attempt-one",
                "REVIEWS_PER_HOUR": "1",
                "FAKE_RATE_LIMIT": "1",
                "RELEASE_FIRST": str(release_first),
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 5
            while (
                "attempt-one" not in invocations.read_text(encoding="utf-8").splitlines()
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            self.assertIn("attempt-one", invocations.read_text(encoding="utf-8").splitlines())
            second = subprocess.run(
                ["bash", str(script), "review", "--agent"],
                env={**env, "REQUEST_ID": "attempt-two", "REVIEWS_PER_HOUR": "1", "FAKE_RATE_LIMIT": "0"},
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        finally:
            release_first.touch()
            try:
                first_stdout, first_stderr = first.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(first.pid, signal.SIGKILL)
                first_stdout, first_stderr = first.communicate(timeout=5)
        self.assertEqual(first.returncode, 76, first_stderr or first_stdout)
        self.assertEqual(second.returncode, 75, second.stderr)
        self.assertEqual(invocations.read_text(encoding="utf-8").splitlines(), ["attempt-one"])
        self.assertEqual(ledger.read_text(encoding="utf-8"), "")

        ledger.write_text("", encoding="utf-8")
        invocations.write_text("", encoding="utf-8")
        release_first.unlink()
        first = subprocess.Popen(
            ["bash", str(script), "review", "--agent"],
            env={
                **env,
                "REQUEST_ID": "attempt-one",
                "REVIEWS_PER_HOUR": "2",
                "FAKE_RATE_LIMIT": "1",
                "RELEASE_FIRST": str(release_first),
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 5
            while (
                "attempt-one" not in invocations.read_text(encoding="utf-8").splitlines()
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            self.assertIn("attempt-one", invocations.read_text(encoding="utf-8").splitlines())
            second = subprocess.run(
                ["bash", str(script), "review", "--agent"],
                env={**env, "REQUEST_ID": "attempt-two", "REVIEWS_PER_HOUR": "2", "FAKE_RATE_LIMIT": "0"},
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        finally:
            release_first.touch()
            try:
                first_stdout, first_stderr = first.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(first.pid, signal.SIGKILL)
                first_stdout, first_stderr = first.communicate(timeout=5)
        self.assertEqual(first.returncode, 76, first_stderr or first_stdout)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(invocations.read_text(encoding="utf-8").splitlines(), ["attempt-one", "attempt-two"])
        remaining = ledger.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(remaining), 1)
        self.assertIn("attempt-two", remaining[0])


class RateLimitDisplayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)

    def invoke(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(cli, "console", cli.Console(file=out, width=200)):
            rc = cli.main(self.ws.argv(*args))
        return rc, out.getvalue()

    def test_list_shows_an_active_reset_and_hides_an_expired_one(self) -> None:
        self.ws.state.record_provider_limit("team-a", time.time() + 600, 3)
        self.ws.state.record_provider_limit("team-b", time.time() - 600, 3)
        rc, text = self.invoke("list", "--no-auth-check", "--json")
        rows = {row["profile"]: row for row in json.loads(text)}
        self.assertEqual(rc, 0)
        self.assertTrue(rows["team-a"]["coderabbit_limit_resets_at"].endswith("Z"))
        self.assertIsNone(rows["team-b"]["coderabbit_limit_resets_at"])
        rc, table = self.invoke("list", "--no-auth-check")
        self.assertEqual(table.count("CodeRabbit limit until"), 1)

    def test_list_rechecks_reset_after_the_sign_in_probe(self) -> None:
        self.ws.state.record_provider_limit("team-a", 150.0, 3)
        self.ws.state.record_provider_limit("team-b", 250.0, 3)
        with (
            mock.patch.object(cli.time, "time", side_effect=[100.0, 200.0, 200.0]),
            mock.patch.object(docker, "build_image"),
            mock.patch.object(cli, "_logged_in", return_value=(True, None)),
        ):
            rc, text = self.invoke("list", "--json")
        rows = {row["profile"]: row for row in json.loads(text)}
        self.assertEqual(rc, 0)
        self.assertIsNone(rows["team-a"]["coderabbit_limit_resets_at"])
        self.assertTrue(rows["team-b"]["coderabbit_limit_resets_at"].endswith("Z"))

    def test_check_config_warns_when_a_limit_exceeds_the_plan(self) -> None:
        self.ws.state.record_provider_limit("team-a", None, 1)
        self.ws.state.record_provider_limit("team-b", None, 9)
        rc, text = self.invoke("check-config")
        self.assertEqual(rc, 0)
        self.assertIn("CodeRabbit last reported 1 included reviews for team-a", text)
        self.assertNotIn("for team-b", text)


class InstallHealthTests(unittest.TestCase):
    def test_install_origin_reports_only_editable_installs(self) -> None:
        dist = mock.Mock()
        with mock.patch.object(cli.importlib.metadata, "distribution", return_value=dist):
            for raw, expected in (
                (json.dumps({"url": "file:///src/fluffle", "dir_info": {"editable": True}}), "/src/fluffle"),
                (json.dumps({"url": "file:///wheel.whl", "archive_info": {}}), None),
                (json.dumps({"dir_info": {"editable": False}}), None),
                (json.dumps([1]), None),
                ("not json", None),
                (None, None),
            ):
                dist.read_text.return_value = raw
                self.assertEqual(cli._install_origin(), expected)
        missing = cli.importlib.metadata.PackageNotFoundError("fluffle")
        with mock.patch.object(cli.importlib.metadata, "distribution", side_effect=missing):
            self.assertIsNone(cli._install_origin())

    def test_doctor_reports_missing_dependencies_and_editable_installs(self) -> None:
        ws = Workspace(self)
        real_import = cli.importlib.import_module

        def without_argcomplete(name: str):
            if name == "argcomplete":
                raise ImportError(name)
            return real_import(name)

        out = io.StringIO()
        with (
            mock.patch.object(cli.importlib, "import_module", side_effect=without_argcomplete),
            mock.patch.object(cli, "_install_origin", return_value="/src/fluffle"),
            mock.patch.object(docker, "check_daemon", return_value=(True, "29.0")),
            contextlib.redirect_stdout(out),
        ):
            rc = cli.main(ws.argv("doctor"))
        self.assertEqual(rc, 1)
        self.assertIn("runtime dependency 'argcomplete' is missing", out.getvalue())
        self.assertIn("editable checkout (/src/fluffle)", out.getvalue())

"""Exercise saved inputs and independent profile quotas through the shared coordinator."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

from fluffle import cli, docker
from fluffle.config import ConfigError
from fluffle.grouped import GroupedReviews
from fluffle.request_store import RequestStore
from tests.support import Workspace
from tests.test_dashboard_server import Server


class GroupedIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        patcher = patch.object(docker, "daemon_id", return_value="daemon-a")
        patcher.start()
        self.addCleanup(patcher.stop)
        target_patcher = patch.object(
            docker,
            "pin_target",
            side_effect=lambda _context, state_dir, request_id, run_id: docker.DockerTarget(
                state_dir / "docker-targets" / request_id / run_id / "config", f"fluffle-{run_id}"
            ),
        )
        target_patcher.start()
        self.addCleanup(target_patcher.stop)

    def git(self, repo: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], text=True, capture_output=True, check=True, timeout=20
        ).stdout.strip()

    def test_worker_rejection_before_dispatch_confirms_cleanup(self) -> None:
        workspace = Workspace(self)
        repo = workspace.root / "projects" / "app"
        self.git(repo, "init")
        self.git(
            repo,
            "-c",
            "user.name=Alice Example",
            "-c",
            "user.email=alice@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "base",
        )
        image = "sha256:" + "1" * 64
        coordinator = GroupedReviews(workspace.config(), workspace.state, None, workspace.base, image=image)
        request, runs = coordinator.create(str(repo), ["team-a"], base="HEAD")

        with (
            patch.object(docker, "verify_worker_runtime"),
            patch("fluffle.grouped._check_worker_symlinks", side_effect=ConfigError("unsafe symbolic link")),
            patch.object(docker, "release_target") as release_target,
            patch.object(docker, "run_container") as run_container,
        ):
            self.assertEqual(coordinator.execute(request["id"], runs), 1)
        run_container.assert_not_called()
        release_target.assert_called_once()
        (result,) = coordinator.store.runs(request["id"])
        self.assertEqual(result["status"], "failure")
        self.assertTrue(result["docker_cleanup_confirmed"])

    def test_retry_after_the_source_head_and_local_changes_move(self) -> None:
        workspace = Workspace(self)
        repo = workspace.root / "projects" / "app"
        self.git(repo, "init")
        self.git(repo, "config", "user.name", "Alice Example")
        self.git(repo, "config", "user.email", "alice@example.com")
        tracked = repo / "tracked.txt"
        tracked.write_text("base\n", encoding="utf-8")
        self.git(repo, "add", "tracked.txt")
        self.git(repo, "commit", "-m", "base")
        base = self.git(repo, "rev-parse", "HEAD")
        tracked.write_text("committed\n", encoding="utf-8")
        self.git(repo, "commit", "-am", "head")
        head = self.git(repo, "rev-parse", "HEAD")
        tracked.write_text("selected edit\n", encoding="utf-8")
        (repo / "added.txt").write_text("selected addition\n", encoding="utf-8")

        image = "sha256:" + "1" * 64
        coordinator = GroupedReviews(workspace.config(), workspace.state, None, workspace.base, image=image)
        request, initial = coordinator.create(
            str(repo), ["team-a", "team-b"], base=base, local=True, include_untracked=True
        )
        workspace.stamp("team-a", 2)
        request_id = request["id"]
        checked = []

        real_review_command = docker.review_command

        def review_command(**kwargs):
            checkout = kwargs["repo"]
            self.assertEqual(kwargs["image"], image)
            self.assertTrue(kwargs["rootless"])
            checked.append((kwargs["profile"], kwargs["request_id"]))
            self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), head)
            self.assertIn(head, kwargs["review_args"])
            self.assertEqual((checkout / "tracked.txt").read_text(encoding="utf-8"), "selected edit\n")
            self.assertEqual((checkout / "added.txt").read_text(encoding="utf-8"), "selected addition\n")
            self.assertIn("added.txt", self.git(checkout, "diff", "--cached", "--name-only").splitlines())
            self.assertEqual(kwargs["expected_head"], head)
            return real_review_command(**kwargs)

        def run_container(command, *, log_path, **kwargs):
            self.assertIn(f"FLUFFLE_PINNED_HEAD={head}", command)
            run_id = log_path.stem
            profile = next(profile for profile, checked_id in checked if checked_id == run_id)
            report = workspace.state.review_dir(profile) / f"{run_id}.txt"
            report.write_text(
                json.dumps({"type": "complete", "status": "review_completed", "reviewedFiles": ["tracked.txt"]}) + "\n",
                encoding="utf-8",
            )
            return 0

        with (
            patch.object(docker, "build_image"),
            patch.object(docker, "verify_worker_runtime") as verify_runtime,
            patch.object(docker, "probe_status", return_value=(True, None)),
            patch.object(docker, "review_command", side_effect=review_command),
            patch.object(docker, "run_container", side_effect=run_container),
        ):
            coordinator.execute(request_id, initial)
            tracked.write_text("subsequent change\n", encoding="utf-8")
            self.git(repo, "commit", "-am", "move source head")
            (repo / "added.txt").unlink()
            first_b = next(run for run in initial if run["profile"] == "team-b")
            retry = coordinator.retry(request_id, first_b["id"])
            coordinator.execute(request_id, retry)
            additional = coordinator.add(request_id, "team-a")
            coordinator.execute(request_id, additional)

        runs = RequestStore(workspace.state).runs(request_id)
        self.assertEqual(verify_runtime.call_count, 4)
        self.assertTrue(all(isinstance(call.args[0], docker.DockerTarget) for call in verify_runtime.call_args_list))
        self.assertEqual(len(runs), 4)
        self.assertEqual(retry[0]["retry_of"], first_b["id"])
        self.assertCountEqual(checked, [(run["profile"], run["id"]) for run in runs])
        self.assertEqual(additional[0]["profile"], "team-a")
        self.assertNotEqual(first_b["id"], retry[0]["id"])
        self.assertEqual({row["request_id"] for row in workspace.state.read_runs()}, {run_id for _, run_id in checked})
        for _, run_id in checked:
            self.assertEqual(workspace.state.read_evidence(run_id)["requested_base_commit"], head)
            self.assertEqual(workspace.state.read_evidence(run_id)["runner_image_id"], image)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(cli.main(workspace.argv("logs", run_id)), 0)
            self.assertIn("review_completed", output.getvalue())

        server = Server(self, workspace, grouped=coordinator)
        status, payload = server.request("GET", "/api/data")
        self.assertEqual(status, 200)
        (dashboard_request,) = json.loads(payload)["requests"]
        self.assertEqual(dashboard_request["id"], request_id)
        self.assertEqual(dashboard_request["base"], base)
        self.assertEqual(dashboard_request["head"], head)
        self.assertEqual(
            [row["id"] for row in dashboard_request["runs"]],
            [row["id"] for row in runs],
        )
        self.assertTrue(all(row["retryable"] for row in dashboard_request["runs"]))
        status, report = server.request("GET", "/report/" + retry[0]["id"])
        self.assertEqual(status, 200)
        self.assertIn(b"review_completed", report)

    def test_same_attempt_cannot_launch_twice_across_coordinators(self) -> None:
        workspace = Workspace(self)
        repo = workspace.root / "projects" / "app"
        self.git(repo, "init")
        self.git(
            repo,
            "-c",
            "user.name=alice-example",
            "-c",
            "user.email=alice@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "base",
        )
        first = GroupedReviews(workspace.config(), workspace.state, None, workspace.base)
        second = GroupedReviews(workspace.config(), workspace.state, None, workspace.base)
        request, attempts = first.create(str(repo), ["team-a"], base="HEAD")
        request_id = request["id"]
        started, release = Event(), Event()

        def review(*args, **kwargs):
            started.set()
            if not release.wait(5):
                raise AssertionError("The competing worker did not complete.")
            run_id = kwargs["request_id"]
            workspace.state.append_run({"request_id": run_id, "result": "success"})
            workspace.state.write_evidence(run_id, {"completion_status": "review_completed"})
            return 0

        with patch("fluffle.grouped.run_review", side_effect=review) as launch, ThreadPoolExecutor() as pool:
            run = pool.submit(first.execute, request_id, attempts)
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(second.execute(request_id, attempts), 0)
            finally:
                release.set()
            self.assertEqual(run.result(timeout=5), 0)
            self.assertEqual(second.execute(request_id, attempts), 0)
            launch.assert_called_once()

        (saved,) = first.store.runs(request_id)
        self.assertEqual(saved["status"], "complete")

    def test_detached_startup_records_missing_settings_in_private_state(self) -> None:
        workspace = Workspace(self)
        repo = workspace.root / "projects" / "app"
        self.git(repo, "init")
        self.git(
            repo,
            "-c",
            "user.name=alice-example",
            "-c",
            "user.email=alice@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "base",
        )
        manager = GroupedReviews(workspace.config(), workspace.state, None, workspace.base)
        request, attempts = manager.create(str(repo), ["team-a"], base="HEAD")
        workspace.conf.unlink()
        worker = subprocess.run(
            [
                sys.executable,
                "-m",
                "fluffle",
                *workspace.argv("request", "_execute", request["id"], attempts[0]["id"]),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(worker.returncode, 2, worker.stderr)
        (saved,) = manager.store.runs(request["id"])
        self.assertEqual(saved["status"], "failure")
        self.assertIn("no settings yet", saved["reason"])

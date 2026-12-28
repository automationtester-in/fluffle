"""Focused tests for grouped review coordination."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future, wait
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from fluffle import docker, onboard, policy
from fluffle.config import ConfigError
from fluffle.grouped import (
    GroupedReviews,
    _check_worker_symlinks,
    abandoned_run,
    recovered_run,
    remove_attempt_container,
    settle_abandoned,
    terminal_cleanup_pending,
)
from fluffle.review import EXIT_INTERRUPTED, EXIT_OK, EXIT_QUOTA, EXIT_RATE_LIMITED
from fluffle.state import process_started
from tests.support import Workspace


class GroupedTests(unittest.TestCase):
    def test_worker_refuses_links_to_other_runner_mounts(self) -> None:
        root = Path.cwd()
        regular = Mock()
        regular.is_symlink.return_value = False
        link = Mock()
        link.is_symlink.return_value = True
        link.readlink.return_value = Path("sibling.txt")
        with patch.object(Path, "rglob", return_value=[regular, link]):
            _check_worker_symlinks(root)
            link.readlink.return_value = Path("../outside.txt")
            with self.assertRaisesRegex(ConfigError, "could leave the checkout"):
                _check_worker_symlinks(root)
            link.readlink.return_value = root / "even-an-absolute-link-inside"
            with self.assertRaisesRegex(ConfigError, "could leave the checkout"):
                _check_worker_symlinks(root)

    def setUp(self) -> None:
        daemon = patch.object(docker, "daemon_id", return_value="daemon-a")
        self.daemon_id = daemon.start()
        self.addCleanup(daemon.stop)
        self.workspace = Workspace(self)
        self.repo = self.workspace.root / "projects" / "app"
        self.git("init")
        self.git("config", "user.name", "Alice Example")
        self.git("config", "user.email", "alice@example.com")
        (self.repo / "file.txt").write_text("saved\n", encoding="utf-8")
        self.git("add", "file.txt")
        self.git("commit", "-m", "base")
        self.base = self.git("rev-parse", "HEAD")
        self.coordinator = GroupedReviews(self.workspace.config(), self.workspace.state, None, self.workspace.base)
        pin = patch.object(
            docker,
            "pin_target",
            side_effect=lambda _context, state_dir, request_id, run_id: docker.DockerTarget(
                state_dir / "docker-targets" / request_id / run_id / "config", f"fluffle-{run_id}"
            ),
        )
        pin.start()
        self.addCleanup(pin.stop)

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], capture_output=True, text=True, check=True
        ).stdout.strip()

    def test_a_request_does_not_save_history_from_another_repository(self) -> None:
        pointer = self.workspace.root / "projects" / "pointer"
        pointer.mkdir()
        (pointer / ".git").write_text(f"gitdir: {self.repo / '.git'}\n", encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "does not link back to it.*Nothing was saved"):
            self.coordinator.create(str(pointer), ["team-a"], base=self.base)
        self.assertEqual(self.coordinator.store.list(), [])

    def test_a_checkout_whose_metadata_is_swapped_while_saving_saves_nothing(self) -> None:
        other = self.workspace.root / "projects" / "other"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(other)], check=True, capture_output=True)
        save_pack = self.coordinator.store._save_pack

        def swap(*args: object) -> str:
            digest = save_pack(*args)
            (self.repo / ".git").rename(self.workspace.base / "moved.git")
            (other / ".git").rename(self.repo / ".git")  # as valid as the first, with the same HEAD and branch
            return digest

        with (
            patch.object(self.coordinator.store, "_save_pack", side_effect=swap),
            self.assertRaisesRegex(ConfigError, "metadata changed while saving, so no request was saved"),
        ):
            self.create()
        self.assertEqual(self.coordinator.store.list(), [])

    def create(self, profiles: list[str] | None = None, *, local: bool = False) -> tuple[dict, list[dict]]:
        return self.coordinator.create(str(self.repo), profiles or ["team-a"], base=self.base, local=local)

    def test_create_rejects_empty_duplicate_and_unknown_profiles(self) -> None:
        with self.assertRaisesRegex(ConfigError, "Choose at least one"):
            self.coordinator.create(str(self.repo), [], base=self.base)
        with self.assertRaisesRegex(ConfigError, "only once"):
            self.create(["team-a", "team-a"])
        with self.assertRaises(ConfigError):
            self.create(["unknown"])

    def test_create_add_retry_preserve_profile_and_retry_link(self) -> None:
        request, runs = self.create(["team-a", "team-b"])
        with self.assertRaisesRegex(ConfigError, "team-a already has an attempt in progress"):
            self.coordinator.add(request["id"], "team-a")
        self.coordinator.stop(request["id"], runs[0]["id"])
        added = self.coordinator.add(request["id"], "team-a")
        with self.assertRaisesRegex(ConfigError, "Wait for this attempt"):
            self.coordinator.retry(request["id"], runs[1]["id"])
        self.coordinator.stop(request["id"], runs[1]["id"])
        retry = self.coordinator.retry(request["id"], runs[1]["id"])
        self.assertEqual(added[0]["profile"], "team-a")
        self.assertEqual(retry[0]["profile"], "team-b")
        self.assertEqual(retry[0]["retry_of"], runs[1]["id"])
        with self.assertRaisesRegex(ConfigError, "was not found"):
            self.coordinator.retry(request["id"], "missing")

    @unittest.skipUnless(policy.SNAPSHOTS_SUPPORTED, "offline checks need macOS or Linux")
    def test_add_local_pr_agent_uses_saved_patch_and_retries_without_coderabbit(self):
        state = self.workspace.state
        (self.repo / "file.txt").write_text("change\n", encoding="utf-8")
        request, original = self.create(local=True)
        rid = request["id"]
        with self.assertRaisesRegex(ConfigError, "local Docker"):
            self.coordinator.add(rid, "team-a", provider="pr-agent")
        with self.assertRaisesRegex(ConfigError, "Pin the local"):
            self.coordinator.add(rid, "local", provider="pr-agent")
        image = "sha256:" + "a" * 64
        config = state.root / "reviewers.toml"
        config.write_text(f'[images]\npr-agent="{image}"\nruff="{image}"\n')
        added = self.coordinator.add(rid, "local", provider="pr-agent")
        with self.assertRaisesRegex(ConfigError, "already has"):
            self.coordinator.add(rid, "local", provider="pr-agent")
        (self.repo / "file.txt").write_text("unsaved later edit\n", encoding="utf-8")

        def check(image_id, mount, args, **options):
            self.assertEqual(image_id, image)
            self.assertEqual(args, ["/opt/fluffle/review"])
            self.assertEqual([p.name for p in mount.iterdir()], ["change.diff"])
            diff = (mount / "change.diff").read_text()
            self.assertIn("+change", diff)
            self.assertNotIn("unsaved later edit", diff)
            report = {
                "review": {"key_issues_to_review": [{"relevant_file": "file.txt", "start_line": 1}]},
                "coverage": {
                    "total_chunks": 1,
                    "failed_chunks": 0,
                    "files_not_reviewed": [],
                    "files_partially_reviewed": [],
                },
                "usage": {"total_tokens": 4},
            }
            return 0, json.dumps(report), {}

        with (
            patch.object(docker, "scanner_host", return_value="unix:///example.sock"),
            patch.object(docker, "run_check", side_effect=check) as scanner,
            patch("fluffle.grouped.run_review") as primary,
            patch("fluffle.admission.host_resources", return_value={"cpu_percent": 0, "available_mb": 4096}),
        ):
            self.assertEqual(self.coordinator.execute(rid, added), 0)
            scanner.assert_called_once()
            primary.assert_not_called()
        run = added[0]["id"]
        evidence = state.read_evidence(run)
        self.assertEqual(evidence["provider"], "pr-agent")
        self.assertEqual(evidence["checks"]["pr-agent"]["tokens"], 4)
        self.assertEqual(len(evidence["review_input"]["patch_sha256"]), 64)
        self.assertFalse(evidence["reused"])
        self.assertIn("file.txt:1", state.retained_log(run).read_text())
        self.assertEqual([r["provider"] for r in self.coordinator.store.runs(rid)], ["coderabbit", "pr-agent"])
        self.assertEqual(original[0]["profile"], "team-a")
        config.unlink()
        with self.assertRaisesRegex(ConfigError, "Pin the local"):
            self.coordinator.retry(rid, run)
        config.write_text(f'[images]\npr-agent="{image}"')
        retry = self.coordinator.retry(rid, run)[0]
        self.assertEqual((retry["provider"], retry["retry_of"]), ("pr-agent", run))
        self.coordinator.store.update_run(rid, retry["id"], status="running")
        with patch.object(docker, "stop_container") as stop:
            result = self.coordinator.stop(rid, retry["id"])
            self.assertTrue(result[retry["id"]]["stop_requested"])
            stop.assert_not_called()

    def pin_local_reviewer(self) -> None:
        """Make local attempts possible on every system. The check itself is replaced in these tests."""
        supported = patch.object(policy, "SNAPSHOTS_SUPPORTED", True)
        supported.start()
        self.addCleanup(supported.stop)
        (self.workspace.state.root / "reviewers.toml").write_text(f'[images]\npr-agent="sha256:{"b" * 64}"')

    def test_a_local_attempt_is_refused_where_offline_checks_cannot_run(self):
        self.pin_local_reviewer()
        request, _ = self.create()
        with patch.object(policy, "SNAPSHOTS_SUPPORTED", False):
            with self.assertRaisesRegex(ConfigError, "macOS or Linux"):
                self.coordinator.add(request["id"], "local", provider="pr-agent")

    def test_attempts_of_one_provider_do_not_hold_up_the_other(self):
        """A CodeRabbit profile may be called `local` too."""
        self.pin_local_reviewer()
        store = self.coordinator.store
        for lost in (False, True):
            with self.subTest(lost=lost):
                request, _ = self.create()
                rid = request["id"]
                primary = store.add_runs(rid, ["local"])[0]
                if lost:  # its cleanup is still open, and is not this attempt's business
                    store.update_run(
                        rid, primary["id"], status="failure", execution_claim="lost", docker_cleanup_confirmed=False
                    )
                with patch.object(docker, "remove_review_container", return_value=False) as remove:
                    added = self.coordinator.add(rid, "local", provider="pr-agent")
                remove.assert_not_called()
                self.assertEqual([row["provider"] for row in store.runs(rid)[1:]], ["coderabbit", "pr-agent"])
                for provider in ("coderabbit", "pr-agent"):
                    with self.assertRaises(ConfigError):
                        store.add_runs(rid, ["local"], provider=provider)
                self.coordinator.stop(rid, added[0]["id"])

    def test_an_active_attempt_from_before_providers_were_saved_is_coderabbits(self):
        request, _ = self.create()
        rid = request["id"]
        store = self.coordinator.store
        rows = store.runs(rid)
        del rows[0]["provider"]
        store._write(store.records / rid / "runs.json", rows)
        with self.assertRaisesRegex(ConfigError, "already has an attempt in progress"):
            self.coordinator.add(rid, rows[0]["profile"])
        self.assertEqual(len(store.runs(rid)), 1)

    def test_a_remote_worker_refuses_a_local_attempt(self):
        self.pin_local_reviewer()
        request, _ = self.create()
        worker = GroupedReviews(
            self.workspace.config(), self.workspace.state, None, self.workspace.base, image="sha256:" + "c" * 64
        )
        with self.assertRaisesRegex(ConfigError, "on a local Docker host"):
            worker.add(request["id"], "local", provider="pr-agent")

    def test_a_failed_local_attempt_says_why(self):
        self.pin_local_reviewer()
        request, _ = self.create()
        rid = request["id"]
        check = {"status": "failed", "reason": "cannot capture review diff", "duration_seconds": 1.5}
        with (
            patch.object(docker, "scanner_host", return_value="unix:///example.sock"),
            patch.object(policy.CheckSet, "run", return_value={"pr-agent": check}),
        ):
            added = self.coordinator.add(rid, "local", provider="pr-agent")
            self.assertEqual(self.coordinator.execute(rid, added), 1)
        run = added[0]["id"]
        self.assertIn("cannot capture review diff", self.workspace.state.retained_log(run).read_text(encoding="utf-8"))
        self.assertEqual(self.coordinator.store.runs(rid)[-1]["reason"], "cannot capture review diff")
        summary = self.workspace.state.read_evidence(run)["usage_summary"]
        self.assertEqual(summary, "PR-Agent (local) failed · 1.5s · tokens unknown")

    @unittest.skipUnless(policy.SNAPSHOTS_SUPPORTED, "offline checks need macOS or Linux")
    def test_a_local_attempt_reviews_mode_and_link_changes_of_the_saved_edits(self):
        self.pin_local_reviewer()
        report = {
            "review": {"key_issues_to_review": []},
            "coverage": {
                "total_chunks": 1,
                "failed_chunks": 0,
                "files_not_reviewed": [],
                "files_partially_reviewed": [],
            },
            "usage": {},
        }
        file = self.repo / "file.txt"

        def executable():
            file.chmod(0o755)

        def link():
            file.unlink()
            file.symlink_to("elsewhere")

        def link_and_text():
            link()
            (self.repo / "new.txt").write_text("new\n", encoding="utf-8")

        for change, expected in (
            (executable, [b"new mode 100755"]),
            (link, [b"new file mode 120000", b"+elsewhere"]),
            (link_and_text, [b"new file mode 120000", b"+elsewhere", b"+new"]),
        ):
            with self.subTest(change.__name__):
                change()
                request, _ = self.coordinator.create(str(self.repo), ["team-a"], local=True, include_untracked=True)
                rid = request["id"]
                seen = []

                def check(_image, mount, _args, seen=seen, **_options):
                    seen.append((mount / "change.diff").read_bytes())
                    return 0, json.dumps(report), {}

                with (
                    patch.object(docker, "scanner_host", return_value="unix:///example.sock"),
                    patch.object(docker, "run_check", side_effect=check),
                    patch("fluffle.admission.host_resources", return_value={"cpu_percent": 0, "available_mb": 4096}),
                ):
                    added = self.coordinator.add(rid, "local", provider="pr-agent")
                    self.assertEqual(self.coordinator.execute(rid, added), 0)
                self.assertEqual(self.coordinator.store.runs(rid)[-1]["status"], "complete")
                for text in expected:
                    self.assertIn(text, seen[0])
            self.git("reset", "-q", "--hard")
            self.git("clean", "-qfd")

    @unittest.skipUnless(policy.SNAPSHOTS_SUPPORTED, "offline checks need macOS or Linux")
    def test_a_local_attempt_without_a_change_says_so(self):
        self.pin_local_reviewer()
        request, _ = self.create()  # its head is its base
        rid = request["id"]
        with (
            patch.object(docker, "scanner_host", return_value="unix:///example.sock"),
            patch.object(docker, "run_check") as scanner,
        ):
            added = self.coordinator.add(rid, "local", provider="pr-agent")
            self.assertEqual(self.coordinator.execute(rid, added), 0)
        scanner.assert_not_called()
        self.assertEqual(self.coordinator.store.runs(rid)[-1]["status"], "skipped")
        evidence = self.workspace.state.read_evidence(added[0]["id"])
        self.assertEqual(evidence["checks"]["pr-agent"]["reason"], "no patch to review")

    def test_the_log_of_a_local_attempt_is_there_as_soon_as_it_runs(self):
        """Without one, a reader would ask the selected Docker for a container that does not exist."""
        self.pin_local_reviewer()
        request, _ = self.create()
        state = self.workspace.state
        mark = state.mark_running
        found = []

        def marked(run_id, info):
            found.append((state.running_log(run_id).is_file(), info["provider"]))
            mark(run_id, info)

        with (
            patch.object(docker, "scanner_host", return_value="unix:///example.sock"),
            patch.object(policy.CheckSet, "run", return_value={"pr-agent": {"status": "clean"}}),
            patch.object(state, "mark_running", side_effect=marked),
        ):
            added = self.coordinator.add(request["id"], "local", provider="pr-agent")
            self.assertEqual(self.coordinator.execute(request["id"], added), 0)
        self.assertEqual(found, [(True, "pr-agent")])

    def test_a_local_attempt_that_fails_early_can_be_retried_at_once(self):
        self.pin_local_reviewer()
        request, _ = self.create()
        rid = request["id"]
        added = self.coordinator.add(rid, "local", provider="pr-agent")
        with patch("fluffle.grouped.run_pr_agent_attempt", side_effect=OSError("disk full")):
            self.assertEqual(self.coordinator.execute(rid, added), 1)
        row = self.coordinator.store.runs(rid)[-1]
        self.assertEqual((row["status"], row["reason"]), ("failure", "disk full"))
        self.assertFalse(terminal_cleanup_pending(row))

    def test_a_local_attempt_leaves_the_docker_server_of_coderabbit_alone(self):
        """That server can be another machine, or be down, while the offline check runs here."""
        self.pin_local_reviewer()
        request, _ = self.create()
        rid = request["id"]
        remote = AssertionError("asked the Docker server")
        with (
            patch.object(docker, "scanner_host", return_value="unix:///example.sock"),
            patch.object(docker, "pin_target", side_effect=remote),
            patch.object(docker, "daemon_id", side_effect=remote),
            patch.object(docker, "remove_review_container", side_effect=remote),
            patch.object(policy.CheckSet, "run", return_value={"pr-agent": {"status": "clean"}}),
        ):
            added = self.coordinator.add(rid, "local", provider="pr-agent")
            self.assertEqual(self.coordinator.execute(rid, added), 0)
            row = self.coordinator.store.runs(rid)[-1]
            self.assertEqual(row["status"], "complete")
            self.assertFalse([key for key in row if key in {"docker_context", "docker_daemon_id", "docker_config_dir"}])
            # A worker that died leaves no container of this name. The scanner's own slot has its cleanup.
            for status in ("running", "failure"):
                with self.subTest(status):
                    lost = self.coordinator.add(rid, "local", provider="pr-agent")[0]
                    self.coordinator.store.update_run(
                        rid,
                        lost["id"],
                        status=status,
                        worker_pid=99999999,
                        execution_claim="lost",
                        docker_cleanup_confirmed=False,
                    )
                    retry = self.coordinator.retry(rid, lost["id"])[0]
                    self.assertEqual((retry["provider"], retry["retry_of"]), ("pr-agent", lost["id"]))
                    self.coordinator.stop(rid, retry["id"])

    def test_an_interrupted_local_attempt_has_no_container_to_stop(self):
        self.pin_local_reviewer()
        request, _ = self.create()
        rid = request["id"]
        started = threading.Event()

        def check(*args, **_options):
            started.set()
            self.assertTrue(args[4].wait(10))
            return {"pr-agent": {"status": "cancelled"}}

        def interrupted(_futures):
            self.assertTrue(started.wait(10))
            raise KeyboardInterrupt

        with (
            patch.object(docker, "scanner_host", return_value="unix:///example.sock"),
            patch.object(policy.CheckSet, "run", side_effect=check, autospec=True),
            patch("fluffle.grouped.as_completed", side_effect=interrupted),
            patch("fluffle.grouped.stop_running") as stop,
        ):
            added = self.coordinator.add(rid, "local", provider="pr-agent")
            self.assertEqual(self.coordinator.execute(rid, added), EXIT_INTERRUPTED)
        stop.assert_not_called()
        self.assertEqual(self.coordinator.store.runs(rid)[-1]["status"], "stopped")

    def test_local_pr_agent_completion_and_cancellation(self):
        from fluffle import review

        self.pin_local_reviewer()
        state = self.workspace.state
        request, _ = self.create()
        rid = request["id"]
        for status, expected, code in (
            ("skipped", "skipped", 0),
            ("partial", "failure", 1),
            ("failed", "failure", 1),
            ("cancelled", "stopped", 130),
        ):
            with (
                self.subTest(status=status),
                patch.object(docker, "scanner_host", return_value="unix:///example.sock"),
                patch.object(policy.CheckSet, "run", return_value={"pr-agent": {"status": status}}) as check,
            ):
                added = self.coordinator.add(rid, "local", provider="pr-agent")
                self.assertEqual(self.coordinator.execute(rid, added), code)
                self.assertEqual(check.call_args.kwargs["committed_head"], request["head"])
                self.assertEqual(self.coordinator.store.runs(rid)[-1]["status"], expected)
        cancel = threading.Event()
        cancel.set()
        self.assertEqual(review.run_pr_agent_attempt(state, "cancelled", request, self.repo, cancel, None), 130)

    def test_create_reports_unavailable_home_directory(self) -> None:
        with patch.object(Path, "expanduser", side_effect=RuntimeError("unknown home")):
            with self.assertRaisesRegex(ConfigError, "Could not expand the repository path"):
                self.coordinator.create("projects/app", ["team-a"], base=self.base)

    def test_create_relative_and_outside_paths(self) -> None:
        request, _ = self.coordinator.create("projects/app", ["team-a"], base=self.base)
        self.assertEqual(request["id"].split("-")[0], "req")
        with self.assertRaisesRegex(ConfigError, "inside the configured root"):
            self.coordinator.create("/outside/repo", ["team-a"], base=self.base)
        with self.assertRaisesRegex(ConfigError, "root of a Git checkout"):
            self.coordinator.create("projects/missing", ["team-a"], base=self.base)

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_create_translates_symlink_loop_resolution_failure(self) -> None:
        loop = self.workspace.root / "projects" / "loop"
        loop.symlink_to(loop, target_is_directory=True)
        with self.assertRaisesRegex(ConfigError, "Could not resolve the repository path"):
            self.coordinator.create("projects/loop", ["team-a"], base=self.base)

    def test_create_rejects_repository_key_that_no_longer_matches_selected_checkout(self) -> None:
        with self.assertRaisesRegex(ConfigError, "saved repository now points to a different checkout"):
            self.coordinator.create("projects/app", ["team-a"], base=self.base, expected_repository="projects/other")
        with self.assertRaisesRegex(ConfigError, "saved repository key is invalid"):
            self.coordinator.create("projects/app", ["team-a"], base=self.base, expected_repository="../app")

    def test_create_accepts_the_configured_root_repository_key(self) -> None:
        root = self.workspace.root
        subprocess.run(["git", "-C", str(root), "init"], capture_output=True, check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.name", "Alice Example"], check=True)
        subprocess.run(["git", "-C", str(root), "config", "user.email", "alice@example.com"], check=True)
        (root / "root-file.txt").write_text("root\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "root-file.txt"], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-m", "root base"], capture_output=True, check=True)
        base = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
        request, _ = self.coordinator.create(str(root), ["team-a"], base=base, expected_repository=".")
        self.assertEqual(request["repository"], ".")

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_create_rejects_exact_checkout_retargeted_after_selection(self) -> None:
        alias = self.workspace.root / "projects" / "alias"
        alias.symlink_to(self.repo, target_is_directory=True)
        expected = str(alias.resolve())
        alias.unlink()
        replacement = self.workspace.root / "projects" / "replacement"
        (replacement / ".git").mkdir(parents=True)
        alias.symlink_to(replacement, target_is_directory=True)
        with self.assertRaisesRegex(ConfigError, "selected checkout changed"):
            self.coordinator.create(str(alias), ["team-a"], base=self.base, expected_checkout=expected)

    def test_create_compares_the_checkout_with_is_checkout(self) -> None:
        with (
            patch.object(onboard, "is_checkout", return_value=False),
            self.assertRaisesRegex(ConfigError, "selected checkout changed"),
        ):
            self.coordinator.create(
                "projects/app", ["team-a"], base=self.base, expected_checkout=str(self.repo.resolve())
            )

    def test_create_accepts_repository_under_an_unchanged_root(self) -> None:
        request, _ = self.coordinator.create(
            "projects/app", ["team-a"], base=self.base, expected_repository="projects/app"
        )
        self.assertEqual(request["repository"], "projects/app")

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_create_refuses_root_swapped_to_symlink_before_checkout_resolution(self) -> None:
        other = self.workspace.base / "other"
        shutil.copytree(self.repo, other / "projects" / "app")
        swapped: list[bool] = []

        def swap_root_then_resolve(repo: str) -> Path:
            # Retarget the root just before the checkout is resolved, as a concurrent edit would.
            self.workspace.root.rename(self.workspace.base / "code-moved")
            self.workspace.root.symlink_to(other, target_is_directory=True)
            swapped.append(True)
            return self.workspace.root / repo

        with patch.object(onboard, "repository_path", side_effect=swap_root_then_resolve):
            with self.assertRaisesRegex(ConfigError, "inside the configured root"):
                self.coordinator.create("projects/app", ["team-a"], base=self.base, expected_repository="projects/app")
        self.assertEqual(swapped, [True])
        self.assertEqual(self.coordinator.store.list(), [])

    def test_create_preserves_an_explicit_relative_tilde_directory(self) -> None:
        repo = self.workspace.root / "~" / "app"
        repo.mkdir(parents=True)
        subprocess.run(["git", "-C", str(repo), "init"], capture_output=True, check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Alice Example"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "alice@example.com"], check=True)
        (repo / "file.txt").write_text("tilde\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "file.txt"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], capture_output=True, check=True)
        head = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
        request, _ = self.coordinator.create("./~/app", ["team-a"], base=head)
        self.assertEqual(request["repository"], "~/app")
        redundant, _ = self.coordinator.create(".//~/app", ["team-a"], base=head)
        self.assertEqual(redundant["repository"], "~/app")

    def test_execute_uses_sha_agent_scope_shared_checkout_and_evidence(self) -> None:
        (self.repo / "file.txt").write_text("new saved\n", encoding="utf-8")
        self.git("commit", "-am", "second")
        head = self.git("rev-parse", "HEAD")
        request, runs = self.create(["team-a", "team-b"], local=True)
        seen: list[tuple[Path, list[str], docker.DockerContext]] = []

        def review(*args, **kwargs):
            seen.append((kwargs["selection"].repo, kwargs["review_args"], kwargs["docker_context"]))
            rid = kwargs["request_id"]
            self.workspace.state.append_run({"request_id": rid, "result": "success"})
            self.workspace.state.write_evidence(rid, {"completion_status": "review_completed"})
            return EXIT_OK

        with patch("fluffle.grouped.run_review", side_effect=review):
            self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_OK)
        self.assertEqual(len(seen), 2)
        self.assertIs(seen[0][0], seen[1][0])
        self.assertIsInstance(seen[0][2], docker.DockerTarget)
        self.assertIsInstance(seen[1][2], docker.DockerTarget)
        rows = self.coordinator.store.runs(request["id"])
        self.assertTrue(all(row["docker_cleanup_confirmed"] for row in rows))
        for _, args, _context in seen:
            self.assertEqual(args, ["--base-commit", head, "--agent", "--uncommitted"])
        self.assertEqual({row["status"] for row in self.coordinator.store.runs(request["id"])}, {"complete"})
        self.assertEqual({row["worker_pid"] for row in self.coordinator.store.runs(request["id"])}, {os.getpid()})

        request, runs = self.create()
        seen.clear()
        with patch("fluffle.grouped.run_review", side_effect=review):
            self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_OK)
        self.assertEqual(seen[0][1], ["--base-commit", self.base, "--agent", "--committed"])

    def test_executor_runtime_error_settles_claimed_rows_after_workers_finish(self) -> None:
        request, runs = self.create(["team-a", "team-b"])
        completed: list[str] = []

        def review(*args, **kwargs):
            run_id = kwargs["request_id"]
            completed.append(run_id)
            self.workspace.state.append_run({"request_id": run_id, "result": "success"})
            self.workspace.state.write_evidence(run_id, {"completion_status": "review_completed"})
            return EXIT_OK

        class DispatchFailurePool:
            def __init__(self, **kwargs):
                self.calls = 0
                self.futures = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                wait(self.futures, timeout=2)
                return False

            def submit(self, function, *args):
                self.calls += 1
                if self.calls == 1:
                    future = Future()
                    self.futures.append(future)

                    def run():
                        try:
                            future.set_result(function(*args))
                        except BaseException as exc:
                            future.set_exception(exc)

                    threading.Thread(target=run, daemon=True).start()
                    return future
                raise RuntimeError("executor dispatch failed")

        with (
            patch("fluffle.grouped.ThreadPoolExecutor", DispatchFailurePool),
            patch("fluffle.grouped.run_review", side_effect=review),
        ):
            self.assertEqual(self.coordinator.execute(request["id"], runs), 1)
        rows = self.coordinator.store.runs(request["id"])
        self.assertEqual(completed, [runs[0]["id"]])
        self.assertEqual([row["status"] for row in rows], ["complete", "failure"])

    def test_dispatch_failure_settles_unsubmitted_run_before_waiting_worker_finishes(self) -> None:
        request, runs = self.create(["team-a", "team-b"])
        started = threading.Event()
        release = threading.Event()
        executing = threading.Thread(target=lambda: self.coordinator.execute(request["id"], runs))

        def review(*args, **kwargs):
            started.set()
            self.assertTrue(release.wait(10))
            run_id = kwargs["request_id"]
            self.workspace.state.append_run({"request_id": run_id, "result": "success"})
            self.workspace.state.write_evidence(run_id, {"completion_status": "review_completed"})
            return EXIT_OK

        class DispatchFailurePool:
            def __init__(self, **kwargs):
                self.calls = 0
                self.futures = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                for future in self.futures:
                    future.result(timeout=15)
                return False

            def submit(self, function, *args):
                self.calls += 1
                if self.calls == 2:
                    raise RuntimeError("executor dispatch failed")
                future = Future()
                self.futures.append(future)

                def run():
                    try:
                        future.set_result(function(*args))
                    except BaseException as exc:
                        future.set_exception(exc)

                threading.Thread(target=run, daemon=True).start()
                return future

        with (
            patch("fluffle.grouped.ThreadPoolExecutor", DispatchFailurePool),
            patch("fluffle.grouped.run_review", side_effect=review),
        ):
            executing.start()
            try:
                self.assertTrue(started.wait(10))
                for _ in range(100):
                    rows = self.coordinator.store.runs(request["id"])
                    if rows[1]["status"] == "failure":
                        break
                    threading.Event().wait(0.01)
                self.assertEqual(rows[1]["status"], "failure")
                self.assertTrue(executing.is_alive())
                self.assertEqual(rows[0]["status"], "running")
            finally:
                release.set()
                executing.join(15)
        self.assertFalse(executing.is_alive())
        self.assertEqual([row["status"] for row in self.coordinator.store.runs(request["id"])], ["complete", "failure"])

    def test_completed_future_failure_is_recorded_while_another_worker_is_blocked(self) -> None:
        request, runs = self.create(["team-a", "team-b"])
        release = threading.Event()
        executing = threading.Thread(target=lambda: self.coordinator.execute(request["id"], runs))

        class OneFailedOneBlockedPool:
            def __init__(self, **kwargs):
                self.futures = []

            def __enter__(self):
                return self

            def __exit__(self, *args):
                _, pending = wait(self.futures, timeout=2)
                if pending:
                    raise AssertionError("executor double left submitted futures running")
                return False

            def submit(self, function, *args):
                future = Future()
                self.futures.append(future)
                if len(self.futures) == 1:
                    future.set_exception(RuntimeError("worker setup failed"))
                else:
                    future.set_running_or_notify_cancel()

                    def run():
                        if release.wait(15):
                            future.set_result(function(*args))
                        else:
                            future.set_exception(TimeoutError("test worker was not released"))

                    threading.Thread(target=run, daemon=True).start()
                return future

        def success(*args, **kwargs):
            run_id = kwargs["request_id"]
            self.workspace.state.append_run({"request_id": run_id, "result": "success"})
            self.workspace.state.write_evidence(run_id, {"completion_status": "review_completed"})
            return EXIT_OK

        with (
            patch("fluffle.grouped.ThreadPoolExecutor", OneFailedOneBlockedPool),
            patch("fluffle.grouped.run_review", side_effect=success),
        ):
            executing.start()
            try:
                # Slow hosted runners (Windows) can take over a second to record the failed worker.
                deadline = time.monotonic() + 10
                rows = self.coordinator.store.runs(request["id"])
                while rows[0]["status"] != "failure" and time.monotonic() < deadline:
                    threading.Event().wait(0.01)
                    rows = self.coordinator.store.runs(request["id"])
                self.assertEqual(rows[0]["status"], "failure")
                self.assertTrue(executing.is_alive())
                self.assertEqual(rows[1]["status"], "running")
            finally:
                release.set()
                executing.join(15)
        self.assertFalse(executing.is_alive())
        failed, completed = self.coordinator.store.runs(request["id"])
        self.assertEqual(failed["reason"], "worker setup failed")
        self.assertEqual(completed["status"], "complete")

    def test_enqueue_then_raise_does_not_start_review(self) -> None:
        request, runs = self.create(["team-a"])
        worker_done = threading.Event()

        class EnqueueThenRaisePool:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def submit(self, function, *args):
                threading.Thread(target=lambda: (function(*args), worker_done.set()), daemon=True).start()
                raise RuntimeError("executor dispatch failed after enqueue")

        with (
            patch("fluffle.grouped.ThreadPoolExecutor", EnqueueThenRaisePool),
            patch("fluffle.grouped.run_review") as review,
        ):
            self.assertEqual(self.coordinator.execute(request["id"], runs), 1)
            self.assertTrue(worker_done.wait(10))
        review.assert_not_called()
        self.assertEqual(self.coordinator.store.runs(request["id"])[0]["status"], "failure")

    def test_quota_refusal_is_recorded_with_next_slot_independently(self) -> None:
        request, runs = self.create()
        self.workspace.stamp("team-a", 2)
        with patch("fluffle.grouped.run_review", return_value=EXIT_QUOTA):
            self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_QUOTA)
        row = self.coordinator.store.runs(request["id"])[0]
        self.assertEqual(row["status"], "refused")
        self.assertIn("next slot at", row["reason"])

    def test_coderabbit_rate_limit_is_refused_with_its_reset_time(self) -> None:
        for reset_at, expected in ((1_800_000_000.0, "it resets at 2027-01-15T08:00:00Z"), (None, None)):
            with self.subTest(reset_at=reset_at):
                request, runs = self.create()
                self.workspace.state.record_provider_limit("team-a", reset_at, 3)
                with patch("fluffle.grouped.run_review", return_value=EXIT_RATE_LIMITED):
                    self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_RATE_LIMITED)
                row = self.coordinator.store.runs(request["id"])[0]
                self.assertEqual(row["status"], "refused")
                self.assertTrue(row["reason"].startswith("CodeRabbit's own review limit is reached"))
                if expected:
                    self.assertIn(expected, row["reason"])
                else:
                    self.assertNotIn("resets", row["reason"])

    def test_wait_for_full_profile_does_not_starve_another_profile(self) -> None:
        request, runs = self.create(["team-a", "team-b"])
        started: set[str] = set()
        both_started = threading.Event()
        lock = threading.Lock()

        def review(*args, **kwargs):
            with lock:
                started.add(kwargs["profile_override"])
                if len(started) == 2:
                    both_started.set()
            self.assertTrue(both_started.wait(10))
            run_id = kwargs["request_id"]
            self.workspace.state.append_run({"request_id": run_id, "result": "success"})
            self.workspace.state.write_evidence(run_id, {"completion_status": "review_completed"})
            return EXIT_OK

        with patch("fluffle.grouped.run_review", side_effect=review) as launch:
            self.assertEqual(self.coordinator.execute(request["id"], runs, wait=True), EXIT_OK)
        self.assertEqual(launch.call_count, 2)
        self.assertEqual(started, {"team-a", "team-b"})

    def test_materialize_failure_is_saved_for_every_pending_run(self) -> None:
        request, runs = self.create(["team-a", "team-b"])
        with patch.object(self.coordinator.store, "materialize", side_effect=ConfigError("bad snapshot")):
            self.assertEqual(self.coordinator.execute(request["id"], runs), 1)
        self.assertEqual({row["status"] for row in self.coordinator.store.runs(request["id"])}, {"failure"})
        self.assertEqual({row["reason"] for row in self.coordinator.store.runs(request["id"])}, {"bad snapshot"})

    def test_empty_execute_and_bad_saved_base(self) -> None:
        request, runs = self.create()
        self.assertEqual(self.coordinator.execute(request["id"], []), EXIT_OK)
        metadata_path = self.coordinator.store.records / request["id"] / "request.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata["base"] = "missing-ref"
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        self.assertEqual(self.coordinator.execute(request["id"], runs), 1)
        self.assertIn("could not read repository", self.coordinator.store.runs(request["id"])[0]["reason"])

    def test_execute_refuses_an_unidentified_docker_daemon(self) -> None:
        request, runs = self.create()
        with patch.object(docker, "daemon_id", return_value=None), patch("fluffle.grouped.run_review") as run:
            self.assertEqual(self.coordinator.execute(request["id"], runs), 1)
        run.assert_not_called()
        row = self.coordinator.store.runs(request["id"])[0]
        self.assertEqual(row["status"], "failure")
        self.assertTrue(row["docker_cleanup_confirmed"])

    def test_execute_refuses_daemon_change_at_the_create_boundary(self) -> None:
        request, runs = self.create()
        daemon = patch.object(docker, "daemon_id", side_effect=["daemon-a", "daemon-b"])

        def review(*_args, **kwargs):
            kwargs["on_create_started"]()
            kwargs["on_create_process"](os.getpid())
            return EXIT_OK

        with daemon as probe, patch("fluffle.grouped.run_review", side_effect=review):
            self.assertEqual(self.coordinator.execute(request["id"], runs), 1)
        self.assertEqual(probe.call_count, 2)
        row = self.coordinator.store.runs(request["id"])[0]
        self.assertEqual(row["status"], "failure")
        self.assertIn("daemon changed before container creation", row["reason"])

    def test_timed_out_create_stays_pending_during_daemon_settle_window(self) -> None:
        run = {
            "id": "run-1",
            "status": "running",
            "execution_claim": "claim",
            "docker_create_inflight": True,
        }
        with (
            patch.object(docker, "review_container_present", return_value=False),
            patch.object(docker, "remove_review_container") as remove,
        ):
            self.assertFalse(remove_attempt_container(run, None))
        remove.assert_not_called()

    def test_run_errors_interruption_success_without_history_and_skipped(self) -> None:
        for error in (ConfigError("bad config"), docker.DockerError("docker failed"), OSError("disk failed")):
            request, runs = self.create()
            with patch("fluffle.grouped.run_review", side_effect=error):
                self.assertEqual(self.coordinator.execute(request["id"], runs), 1)
            self.assertEqual(self.coordinator.store.runs(request["id"])[0]["status"], "failure")
        request, runs = self.create()
        with patch("fluffle.grouped.run_review", return_value=EXIT_INTERRUPTED):
            self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_INTERRUPTED)
        self.assertEqual(self.coordinator.store.runs(request["id"])[0]["status"], "stopped")
        request, runs = self.create()
        with patch("fluffle.grouped.run_review", return_value=EXIT_OK):
            self.assertEqual(self.coordinator.execute(request["id"], runs), 1)
        self.assertEqual(self.coordinator.store.runs(request["id"])[0]["status"], "failure")
        request, runs = self.create()

        def skipped(*args, **kwargs):
            rid = kwargs["request_id"]
            self.workspace.state.append_run({"request_id": rid, "result": "skipped"})
            self.workspace.state.write_evidence(rid, {"completion_status": "review_skipped"})
            return EXIT_OK

        with patch("fluffle.grouped.run_review", side_effect=skipped):
            self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_OK)
        self.assertEqual(self.coordinator.store.runs(request["id"])[0]["status"], "skipped")

    def test_unconfirmed_cleanup_keeps_attempt_recoverable(self) -> None:
        request, (attempt,) = self.create()
        with patch("fluffle.grouped.run_review", side_effect=docker.CleanupPendingError("cleanup pending")):
            self.assertEqual(self.coordinator.execute(request["id"], [attempt]), 1)
        row = self.coordinator.store.runs(request["id"])[0]
        self.assertEqual(row["status"], "failure")
        self.assertIn("will check again", row["reason"])
        with self.assertRaisesRegex(ConfigError, "will check again"):
            self.coordinator.retry(request["id"], attempt["id"])
        with patch.object(docker, "remove_review_container", return_value=True):
            retry = self.coordinator.retry(request["id"], attempt["id"])
        self.assertEqual(retry[0]["retry_of"], attempt["id"])

    def test_add_reviewer_cannot_bypass_unconfirmed_cleanup(self) -> None:
        request, (attempt,) = self.create()
        self.coordinator.store.update_run(
            request["id"],
            attempt["id"],
            status="failure",
            execution_claim="claimed",
            worker_pid=os.getpid(),
            docker_cleanup_confirmed=False,
        )
        with (
            patch.object(docker, "remove_review_container", return_value=False),
            self.assertRaisesRegex(ConfigError, "cleanup"),
        ):
            self.coordinator.add(request["id"], "team-a")

    def test_add_reviewer_recovers_terminal_cleanup_before_adding(self) -> None:
        request, (attempt,) = self.create()
        self.coordinator.store.update_run(
            request["id"],
            attempt["id"],
            status="failure",
            execution_claim="claimed",
            worker_pid=os.getpid(),
            docker_cleanup_confirmed=False,
        )
        with patch.object(docker, "remove_review_container", return_value=True):
            (added,) = self.coordinator.add(request["id"], "team-a")
        row = self.coordinator.store.runs(request["id"])[0]
        self.assertTrue(row["docker_cleanup_confirmed"])
        self.assertEqual(added["profile"], "team-a")

    def test_stop_all_records_each_cancel_before_stopping_any_container(self) -> None:
        request, attempts = self.create(profiles=["team-a", "team-b"])
        for attempt in attempts:
            self.coordinator.store.update_run(
                request["id"],
                attempt["id"],
                status="running",
                execution_claim="claim",
                worker_pid=os.getpid(),
            )

        def stop(_target, _name):
            self.assertTrue(all(self.workspace.state.cancel_requested(row["id"]) for row in attempts))
            return True

        with patch.object(docker, "stop_container", side_effect=stop) as stop_container:
            result = self.coordinator.stop(request["id"])
        self.assertEqual(
            result,
            {row["id"]: {"stop_requested": True, "docker_confirmed": True, "status": "running"} for row in attempts},
        )
        self.assertEqual(stop_container.call_count, 2)

    def test_retry_recovers_terminal_attempt_with_pending_cleanup(self) -> None:
        request, (attempt,) = self.create()
        self.coordinator.store.update_run(
            request["id"],
            attempt["id"],
            status="refused",
            reason="CodeRabbit's own review limit is reached",
            execution_claim="claim",
            worker_pid=os.getpid(),
            docker_cleanup_confirmed=False,
        )
        with patch.object(docker, "remove_review_container", return_value=False):
            with self.assertRaisesRegex(ConfigError, "cleanup"):
                self.coordinator.retry(request["id"], attempt["id"])
        with patch.object(docker, "remove_review_container", return_value=True):
            (retry,) = self.coordinator.retry(request["id"], attempt["id"])
        previous = self.coordinator.store.runs(request["id"])[0]
        self.assertTrue(previous["docker_cleanup_confirmed"])
        self.assertEqual(retry["retry_of"], attempt["id"])

    def test_timed_out_create_persists_inflight_state(self) -> None:
        request, (attempt,) = self.create()

        def timeout(*_args, **kwargs):
            kwargs["on_create_started"]()
            kwargs["on_create_process"](os.getpid())
            permit_path = Path(self.coordinator.store.runs(request["id"])[0]["docker_create_permit_path"])
            permit_path.write_bytes(b"permitted")
            raise docker.CreatePendingError("create timed out")

        with (
            patch("fluffle.grouped.docker.release_target", wraps=docker.release_target) as release,
            patch("fluffle.grouped.run_review", side_effect=timeout),
        ):
            self.assertEqual(self.coordinator.execute(request["id"], [attempt]), 1)
        release.assert_not_called()
        row = self.coordinator.store.runs(request["id"])[0]
        self.assertEqual(row["status"], "failure")
        self.assertTrue(row["docker_create_inflight"])
        self.assertTrue(row["docker_create_uncertain"])
        self.assertFalse(row["docker_cleanup_confirmed"])
        self.assertIsNotNone(row["execution_claim"])
        with (
            patch("fluffle.grouped.pid_alive", return_value=False),
            patch.object(docker, "review_container_present") as present,
            patch.object(docker, "remove_review_container") as remove,
        ):
            self.assertTrue(remove_attempt_container(row, None))
        present.assert_not_called()
        remove.assert_not_called()

    def test_create_not_permitted_before_worker_exit_allows_recovery(self) -> None:
        request, (attempt,) = self.create()

        def interrupted_before_permit(*_args, **kwargs):
            kwargs["on_create_started"]()
            kwargs["on_create_process"](2_147_483_647)
            raise docker.CreatePendingError("worker exited before create permit")

        with patch("fluffle.grouped.run_review", side_effect=interrupted_before_permit):
            self.assertEqual(self.coordinator.execute(request["id"], [attempt]), 1)
        row = self.coordinator.store.runs(request["id"])[0]
        self.assertTrue(row["docker_create_uncertain"])
        self.assertFalse(Path(row["docker_create_permit_path"]).exists())
        with (
            patch("fluffle.grouped.pid_alive", return_value=False),
            patch.object(docker, "review_container_present") as present,
        ):
            (retry,) = self.coordinator.retry(request["id"], attempt["id"])
        self.assertEqual(retry["retry_of"], attempt["id"])
        present.assert_not_called()

    def test_create_callbacks_persist_and_clear_the_inflight_marker(self) -> None:
        request, (attempt,) = self.create()

        def review(*_args, **kwargs):
            kwargs["on_create_started"]()
            row = self.coordinator.store.runs(request["id"])[0]
            self.assertTrue(row["docker_create_inflight"])
            kwargs["on_create_process"](os.getpid())
            row = self.coordinator.store.runs(request["id"])[0]
            self.assertEqual(row["docker_create_pid"], os.getpid())
            self.assertEqual(row["docker_create_started"], process_started(os.getpid()))
            self.assertTrue(row["docker_create_uncertain"])
            kwargs["on_create_settled"]()
            row = self.coordinator.store.runs(request["id"])[0]
            self.assertFalse(row["docker_create_inflight"])
            self.assertFalse(row["docker_create_uncertain"])
            with kwargs["start_guard"]() as permitted:
                self.assertTrue(permitted)
            return EXIT_OK

        with patch("fluffle.grouped.run_review", side_effect=review):
            self.coordinator.execute(request["id"], [attempt])

    def test_stale_create_settled_callback_does_not_change_new_owner_state(self) -> None:
        request, (attempt,) = self.create()

        def review(*_args, **kwargs):
            self.coordinator.store.update_run(
                request["id"], attempt["id"], execution_claim="new-owner", docker_create_inflight=True
            )
            with self.assertRaisesRegex(RuntimeError, "no longer belongs"):
                kwargs["on_create_started"]()
            with self.assertRaisesRegex(RuntimeError, "no longer belongs"):
                kwargs["on_create_process"](os.getpid())
            kwargs["on_create_settled"]()
            return EXIT_OK

        with patch("fluffle.grouped.run_review", side_effect=review):
            self.coordinator.execute(request["id"], [attempt])
        row = self.coordinator.store.runs(request["id"])[0]
        self.assertEqual(row["execution_claim"], "new-owner")
        self.assertTrue(row["docker_create_inflight"])

    def test_cleanup_recovery_keeps_quota_refusal_outcome(self) -> None:
        request, (attempt,) = self.create()
        with patch(
            "fluffle.grouped.run_review",
            side_effect=docker.CleanupPendingError("pending", exit_code=EXIT_QUOTA),
        ):
            self.assertEqual(self.coordinator.execute(request["id"], [attempt]), 1)
        row = self.coordinator.store.runs(request["id"])[0]
        self.assertEqual(row["pending_exit_code"], EXIT_QUOTA)
        row = self.coordinator.store.update_run(request["id"], attempt["id"], docker_create_inflight=False)
        with (
            patch("fluffle.grouped.pid_alive", return_value=False),
            patch.object(docker, "remove_review_container", return_value=True),
        ):
            settled = settle_abandoned(
                self.workspace.state,
                self.coordinator.store,
                request["id"],
                row,
                None,
                {},
            )
        self.assertEqual(settled["status"], "refused")
        self.assertEqual(settled["reason"], "hourly allowance is full")

    def test_recovered_run_preserves_pending_quota_exit(self) -> None:
        run = {"id": "attempt", "pending_exit_code": EXIT_QUOTA}
        status, reason = recovered_run(self.workspace.state, {}, run)
        self.assertEqual((status, reason), ("refused", "hourly allowance is full"))

    def test_cleanup_pending_cancel_records_stopped_outcome(self) -> None:
        request, (attempt,) = self.create()

        def cancel_then_raise(*_args, **_kwargs):
            self.workspace.state.request_cancel(attempt["id"])
            raise docker.CleanupPendingError("cleanup pending")

        with patch("fluffle.grouped.run_review", side_effect=cancel_then_raise):
            self.assertEqual(self.coordinator.execute(request["id"], [attempt]), 1)
        row = self.coordinator.store.runs(request["id"])[0]
        self.assertEqual(row["status"], "stopped")
        self.assertEqual(row["pending_reason"], "stopped by user")

    def test_cleanup_recovery_keeps_provider_refusal_outcome(self) -> None:
        request, (attempt,) = self.create()
        with patch(
            "fluffle.grouped.run_review",
            side_effect=docker.CleanupPendingError("pending", exit_code=EXIT_RATE_LIMITED),
        ):
            self.assertEqual(self.coordinator.execute(request["id"], [attempt]), 1)
        row = self.coordinator.store.runs(request["id"])[0]
        self.assertEqual(row["status"], "refused")
        self.assertEqual(row["pending_exit_code"], EXIT_RATE_LIMITED)
        sidecar = self.workspace.state.review_account_path("team-a", attempt["id"])
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        sidecar.write_text("Account: alice-example\n", encoding="utf-8")
        with patch.object(docker, "remove_review_container", return_value=False):
            row = settle_abandoned(self.workspace.state, self.coordinator.store, request["id"], row, None, {})
        self.assertTrue(sidecar.is_file())
        with patch.object(docker, "remove_review_container", return_value=True):
            settled = settle_abandoned(
                self.workspace.state,
                self.coordinator.store,
                request["id"],
                row,
                None,
                {},
            )
        self.assertEqual(
            (settled["status"], settled["reason"]), ("refused", "CodeRabbit's own review limit is reached")
        )
        self.assertFalse(sidecar.exists())

    def test_stale_cleanup_check_does_not_overwrite_a_concurrent_confirmation(self) -> None:
        request, (attempt,) = self.create()
        row = self.coordinator.store.update_run(
            request["id"],
            attempt["id"],
            status="failure",
            reason="review failed",
            execution_claim="claim",
            docker_cleanup_confirmed=False,
        )

        def another_caller_confirms(_run, _context):
            self.coordinator.store.update_run(request["id"], attempt["id"], docker_cleanup_confirmed=True)
            return False

        with patch("fluffle.grouped.remove_attempt_container", side_effect=another_caller_confirms):
            settled = settle_abandoned(self.workspace.state, self.coordinator.store, request["id"], row, None, {})
        self.assertTrue(settled["docker_cleanup_confirmed"])
        self.assertEqual(settled["reason"], "review failed")

    def test_stale_cleanup_check_does_not_overwrite_new_create_state(self) -> None:
        request, (attempt,) = self.create()
        row = self.coordinator.store.update_run(
            request["id"],
            attempt["id"],
            status="failure",
            reason="cleanup pending",
            execution_claim="claim",
            docker_cleanup_confirmed=False,
            docker_create_inflight=False,
        )

        def concurrent_create(_run, _context):
            self.coordinator.store.update_run(
                request["id"],
                attempt["id"],
                docker_create_inflight=True,
                docker_create_uncertain=True,
                docker_create_permit_path="/tmp/create-permitted",
            )
            return True

        with patch("fluffle.grouped.remove_attempt_container", side_effect=concurrent_create):
            settled = settle_abandoned(self.workspace.state, self.coordinator.store, request["id"], row, None, {})
        self.assertTrue(settled["docker_create_inflight"])
        self.assertTrue(settled["docker_create_uncertain"])
        self.assertFalse(settled["docker_cleanup_confirmed"])

    def test_recovery_preserves_pending_interruption_and_rate_limit_outcomes(self) -> None:
        for code, expected in (
            (EXIT_INTERRUPTED, ("stopped", "stopped by user")),
            (EXIT_RATE_LIMITED, ("refused", "CodeRabbit's own review limit is reached")),
            (999, ("failure", "worker exited")),
        ):
            with self.subTest(code=code):
                self.assertEqual(
                    recovered_run(
                        self.workspace.state, {}, {"id": "run-1", "pending_exit_code": code}, "worker exited"
                    ),
                    expected,
                )

    def test_inflight_create_is_removed_only_when_exact_container_is_found(self) -> None:
        run = {
            "id": "run-1",
            "status": "running",
            "execution_claim": "claim",
            "docker_create_inflight": True,
            "docker_create_supervised": True,
        }
        with (
            patch.object(docker, "review_container_present", return_value=True),
            patch.object(docker, "remove_review_container", return_value=True) as remove,
        ):
            self.assertTrue(remove_attempt_container(run, None))
            remove.assert_called_once_with(None, "fluffle-run-1")

    def test_supervised_create_refuses_cleanup_when_container_presence_is_unknown(self) -> None:
        run = {
            "id": "run-1",
            "status": "running",
            "execution_claim": "claim",
            "docker_create_inflight": True,
            "docker_create_supervised": True,
        }
        with (
            patch.object(docker, "review_container_present", return_value=None),
            patch.object(docker, "remove_review_container") as remove,
        ):
            self.assertFalse(remove_attempt_container(run, None))
        remove.assert_not_called()

    def test_supervised_create_process_id_mismatch_allows_presence_check(self) -> None:
        run = {
            "id": "run-1",
            "status": "running",
            "execution_claim": "claim",
            "docker_create_inflight": True,
            "docker_create_supervised": True,
            "docker_create_pid": os.getpid(),
            "docker_create_started": "old-process-marker",
        }
        with (
            patch("fluffle.grouped.pid_alive", return_value=True),
            patch("fluffle.grouped.process_started", return_value="new-process-marker"),
            patch.object(docker, "review_container_present", return_value=False) as present,
            patch.object(docker, "remove_review_container", return_value=True),
        ):
            self.assertTrue(remove_attempt_container(run, None))
        present.assert_called_once_with(None, "fluffle-run-1")

    def test_retry_recovers_permitted_create_when_a_name_fence_can_be_installed(self) -> None:
        request, (attempt,) = self.create()
        self.coordinator.store.update_run(
            request["id"],
            attempt["id"],
            status="failure",
            worker_pid=2_147_483_647,
            execution_claim="claim",
            docker_context="ctx",
            docker_daemon_id="daemon-a",
            docker_create_inflight=True,
            docker_create_supervised=True,
            docker_create_uncertain=True,
        )
        with patch.object(docker, "settle_uncertain_create", side_effect=[False, True]) as settle:
            with self.assertRaisesRegex(ConfigError, "could not confirm container cleanup"):
                self.coordinator.retry(request["id"], attempt["id"])
            (retry,) = self.coordinator.retry(request["id"], attempt["id"])
        self.assertEqual(retry["retry_of"], attempt["id"])
        self.assertNotEqual(retry["id"], attempt["id"])
        self.assertEqual(settle.call_count, 2)

    def test_supervised_create_waits_for_its_helper_to_exit_before_cleanup(self) -> None:
        run = {
            "id": "run-1",
            "status": "running",
            "execution_claim": "claim",
            "docker_create_inflight": True,
            "docker_create_supervised": True,
            "docker_create_pid": os.getpid(),
            "docker_create_started": process_started(os.getpid()),
        }
        with (
            patch("fluffle.grouped.pid_alive", return_value=True),
            patch("fluffle.grouped.process_started", return_value=run["docker_create_started"]),
            patch.object(docker, "review_container_present") as present,
        ):
            self.assertFalse(remove_attempt_container(run, None))
        present.assert_not_called()

    def test_supervised_create_can_settle_after_its_helper_exits_without_a_container(self) -> None:
        run = {
            "id": "run-1",
            "status": "running",
            "execution_claim": "claim",
            "docker_create_inflight": True,
            "docker_create_supervised": True,
        }
        with (
            patch.object(docker, "review_container_present", return_value=False),
            patch.object(docker, "remove_review_container", return_value=True) as remove,
        ):
            self.assertTrue(remove_attempt_container(run, None))
        remove.assert_called_once_with(None, "fluffle-run-1")

    def test_cleanup_error_does_not_replace_a_concurrent_terminal_result(self) -> None:
        request, (attempt,) = self.create()

        def complete_then_raise(*args, **kwargs):
            self.coordinator.store.update_run(request["id"], attempt["id"], status="complete", reason="done")
            raise docker.CleanupPendingError("cleanup pending")

        with patch("fluffle.grouped.run_review", side_effect=complete_then_raise):
            self.assertEqual(self.coordinator.execute(request["id"], [attempt]), EXIT_OK)
        row = self.coordinator.store.runs(request["id"])[0]
        self.assertEqual((row["status"], row["reason"]), ("complete", "done"))

    def test_quota_without_next_slot_and_marker_watcher(self) -> None:
        request, runs = self.create()
        with patch("fluffle.grouped.run_review", return_value=EXIT_QUOTA):
            self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_QUOTA)
        self.assertEqual(self.coordinator.store.runs(request["id"])[0]["reason"], "hourly allowance is full")
        request, runs = self.create()
        watcher_polled = threading.Event()
        cancel_requested = self.workspace.state.cancel_requested

        def observe_cancel_marker(run_id: str) -> bool:
            requested = cancel_requested(run_id)
            watcher_polled.set()
            return requested

        def stop_from_another_process(*args, **kwargs):
            run_id = kwargs["request_id"]
            self.assertTrue(watcher_polled.wait(10))
            self.workspace.state.request_cancel(run_id)
            cancel = kwargs["cancellation"]
            self.assertTrue(cancel.wait(10))
            return EXIT_INTERRUPTED

        with (
            patch.object(self.workspace.state, "cancel_requested", side_effect=observe_cancel_marker),
            patch("fluffle.grouped.run_review", side_effect=stop_from_another_process),
        ):
            self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_INTERRUPTED)

        request, runs = self.create()

        def quota_after_stop(*args, **kwargs):
            self.workspace.state.request_cancel(kwargs["request_id"])
            return EXIT_QUOTA

        with patch("fluffle.grouped.run_review", side_effect=quota_after_stop):
            self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_INTERRUPTED)
        row = self.coordinator.store.runs(request["id"])[0]
        self.assertEqual(row["status"], "stopped")
        self.assertFalse(self.workspace.state.cancel_requested(row["id"]))

    def test_stop_after_runner_history_keeps_success_and_clears_marker(self) -> None:
        request, (attempt,) = self.create()
        run_id = attempt["id"]

        def finish_then_stop(*args, **kwargs):
            self.workspace.state.append_run({"request_id": run_id, "result": "success"})
            self.workspace.state.write_evidence(run_id, {"completion_status": "review_completed"})
            self.assertEqual(
                self.coordinator.stop(request["id"], run_id),
                {run_id: {"stop_requested": True, "docker_confirmed": True, "status": "running"}},
            )
            self.assertTrue(self.workspace.state.cancel_requested(run_id))
            return EXIT_OK

        with (
            patch("fluffle.grouped.run_review", side_effect=finish_then_stop),
            patch.object(docker, "stop_container", return_value=True),
        ):
            self.assertEqual(self.coordinator.execute(request["id"], [attempt]), EXIT_OK)
        self.assertEqual(self.coordinator.store.runs(request["id"])[0]["status"], "complete")
        self.assertFalse(self.workspace.state.cancel_requested(run_id))

    def test_recovery_preserves_attempt_claimed_after_a_pending_read(self) -> None:
        request, (pending,) = self.create()
        request_id, run_id = request["id"], pending["id"]
        current = self.coordinator.store.update_run(request_id, run_id, status="running", worker_pid=os.getpid())
        self.assertEqual(
            settle_abandoned(self.workspace.state, self.coordinator.store, request_id, pending, None, {}), current
        )
        self.assertEqual(self.coordinator.store.runs(request_id), [current])

    def test_retry_waits_for_dead_workers_container_cleanup(self) -> None:
        request, (attempt,) = self.create()
        request_id, run_id = request["id"], attempt["id"]
        self.coordinator.store.update_run(
            request_id,
            run_id,
            status="running",
            worker_pid=123,
            docker_context="worker-context",
        )
        with (
            patch("fluffle.grouped.pid_alive", return_value=False),
            patch.object(docker, "remove_review_container", side_effect=[False, False, True]) as cleanup,
        ):
            for _ in range(2):
                with self.assertRaisesRegex(ConfigError, "could not confirm container cleanup"):
                    self.coordinator.retry(request_id, run_id)
                self.assertEqual(len(self.coordinator.store.runs(request_id)), 1)
            retry = self.coordinator.retry(request_id, run_id)
        self.assertEqual(retry[0]["retry_of"], run_id)
        self.assertEqual(self.coordinator.store.runs(request_id)[0]["status"], "failure")
        self.assertEqual(cleanup.call_count, 3)
        cleanup.assert_called_with("worker-context", f"fluffle-{run_id}")

    def test_cleanup_is_unconfirmed_on_a_different_docker_host(self) -> None:
        run = {"id": "run-1", "worker_pid": 5, "docker_context": None, "docker_host": "tcp://original:2376"}
        with patch.object(docker, "remove_review_container", return_value=True) as cleanup:
            with patch.dict(os.environ, {"DOCKER_HOST": "tcp://other:2376"}):
                self.assertFalse(remove_attempt_container(run, None))
            cleanup.assert_not_called()
            with patch.dict(os.environ, {"DOCKER_HOST": "tcp://original:2376"}):
                self.assertTrue(remove_attempt_container(run, None))
            with patch.dict(os.environ, {"DOCKER_HOST": "tcp://original:2376", "DOCKER_CONTEXT": "other"}):
                self.assertTrue(remove_attempt_container(run, None))
            with patch.dict(os.environ, {"DOCKER_CONTEXT": "other"}) as env:
                env.pop("DOCKER_HOST", None)
                self.assertFalse(remove_attempt_container({**run, "docker_host": None}, None))
            self.assertTrue(remove_attempt_container({**run, "docker_context": "ctx"}, None))
            cleanup.assert_called_with("ctx", "fluffle-run-1")
            cleanup.reset_mock()
            # A saved daemon ID must match the daemon the context reaches now.
            self.daemon_id.return_value = "daemon-b"
            self.assertFalse(
                remove_attempt_container({**run, "docker_context": "ctx", "docker_daemon_id": "daemon-a"}, None)
            )
            cleanup.assert_not_called()
            self.daemon_id.return_value = "daemon-a"
            self.assertTrue(
                remove_attempt_container({**run, "docker_context": "ctx", "docker_daemon_id": "daemon-a"}, None)
            )
            # An attempt cancelled before any worker claimed it never reached Docker.
            self.assertTrue(remove_attempt_container({"id": "run-2", "docker_context": None}, None))
        self.daemon_id.assert_called_with("ctx")

    def test_uncertain_create_with_a_permit_marker_uses_the_recorded_daemon(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "create-permitted"
            marker.touch()
            run = {
                "id": "run-1",
                "worker_pid": 5,
                "docker_context": "ctx",
                "docker_daemon_id": "daemon-a",
                "docker_create_inflight": True,
                "docker_create_supervised": True,
                "docker_create_uncertain": True,
                "docker_create_permit_path": str(marker),
                "docker_create_pid": 2_147_483_647,
            }
            self.daemon_id.return_value = "daemon-a"
            with (
                patch("fluffle.grouped.pid_alive", return_value=False),
                patch.object(docker, "settle_uncertain_create", side_effect=[False, True]) as settle,
                patch.object(docker, "remove_review_container") as remove,
            ):
                self.assertFalse(remove_attempt_container({**run, "docker_daemon_id": None}, None))
                settle.assert_not_called()
                self.assertFalse(remove_attempt_container(run, None))
                self.assertTrue(remove_attempt_container(run, None))
            settle.assert_called_with("ctx", "fluffle-run-1")
            remove.assert_not_called()

            marker.unlink()
            marker.mkdir()
            with (
                patch("fluffle.grouped.pid_alive", return_value=False),
                patch.object(docker, "review_container_present") as present,
            ):
                self.assertFalse(remove_attempt_container(run, None))
            present.assert_not_called()

    def test_confirmed_cleanup_does_not_probe_docker_again(self) -> None:
        run = {"id": "run-1", "status": "failure", "docker_cleanup_confirmed": True}
        with patch.object(docker, "daemon_id") as daemon, patch.object(docker, "remove_review_container") as remove:
            self.assertTrue(remove_attempt_container(run, None))
        daemon.assert_not_called()
        remove.assert_not_called()

    def test_a_reused_pid_does_not_keep_an_attempt_alive(self) -> None:
        run = {"id": "run-1", "status": "running", "worker_pid": 123, "worker_started": "Mon Dec  1 10:00:00 2026"}
        pending = {"id": "run-2", "status": "pending", "launch_pid": 123, "launch_started": "Mon Dec  1 10:00:00 2026"}
        with patch("fluffle.grouped.pid_alive", return_value=True):
            for current, expected in (
                ("Thu Dec  3 09:00:00 2026", True),
                ("Mon Dec  1 10:00:00 2026", False),
                (None, False),
            ):
                with patch("fluffle.grouped.process_started", return_value=current):
                    self.assertEqual(abandoned_run(run), expected)
                    self.assertEqual(abandoned_run(pending), expected)
            with patch("fluffle.grouped.process_started") as probe:
                self.assertFalse(abandoned_run({"id": "run-3", "status": "running", "worker_pid": 123}))
            probe.assert_not_called()

    def test_recovery_rereads_history_saved_during_cleanup(self) -> None:
        request, (attempt,) = self.create()
        request_id, run_id = request["id"], attempt["id"]
        running = self.coordinator.store.update_run(
            request_id, run_id, status="running", worker_pid=123, docker_context="ctx"
        )
        self.coordinator.state.write_evidence(run_id, {"completion_status": "review_completed"})

        def saved_during_cleanup(*_args) -> bool:
            self.coordinator.state.append_run({"request_id": run_id, "result": "success"})
            return True

        with patch.object(docker, "remove_review_container", side_effect=saved_during_cleanup):
            settled = settle_abandoned(self.coordinator.state, self.coordinator.store, request_id, running, None, {})
        self.assertEqual((settled["status"], settled["reason"]), ("complete", "success"))

    def test_retry_confirms_a_finished_attempts_container_is_gone(self) -> None:
        request, (attempt,) = self.create()
        request_id, run_id = request["id"], attempt["id"]
        self.coordinator.store.update_run(
            request_id, run_id, status="stopped", docker_context="worker-context", worker_pid=5
        )
        with patch.object(docker, "remove_review_container", side_effect=[False, True]) as cleanup:
            with self.assertRaisesRegex(ConfigError, "could not confirm container cleanup"):
                self.coordinator.retry(request_id, run_id)
            self.assertEqual(len(self.coordinator.store.runs(request_id)), 1)
            self.assertEqual(self.coordinator.retry(request_id, run_id)[0]["retry_of"], run_id)
        cleanup.assert_called_with("worker-context", f"fluffle-{run_id}")

    def test_stop_pending_and_running_uses_review_stop(self) -> None:
        request, runs = self.create(["team-a", "team-b"])
        self.coordinator.store.update_run(request["id"], runs[1]["id"], status="running")
        with patch.object(docker, "stop_container", return_value=True) as stop:
            result = self.coordinator.stop(request["id"])
        self.assertEqual(
            result,
            {
                runs[0]["id"]: {"stop_requested": True, "docker_confirmed": None, "status": "stopped"},
                runs[1]["id"]: {"stop_requested": True, "docker_confirmed": True, "status": "running"},
            },
        )
        stop.assert_called_once_with(None, f"fluffle-{runs[1]['id']}")
        statuses = {row["id"]: row["status"] for row in self.coordinator.store.runs(request["id"])}
        self.assertEqual(statuses[runs[0]["id"]], "stopped")
        self.assertTrue(self.workspace.state.cancel_requested(runs[1]["id"]))

    def test_worker_stop_checks_the_recorded_daemon_before_signaling_docker(self) -> None:
        request, (attempt,) = self.create()
        self.coordinator.image = "sha256:" + "a" * 64
        target = docker.DockerTarget(self.workspace.base / "docker-config", "pinned")
        run_id = attempt["id"]
        for recorded, reached in ((None, None), ("original", "replacement"), ("original", "original")):
            self.coordinator.store.update_run(
                request["id"],
                run_id,
                status="running",
                docker_daemon_id=recorded,
                docker_config_dir=str(target.config_dir),
                docker_context=target.context,
            )
            with (
                patch.object(docker, "daemon_id", return_value=reached) as daemon,
                patch.object(docker, "stop_container", return_value=True) as stop,
            ):
                self.assertEqual(
                    self.coordinator.stop(request["id"], run_id),
                    {
                        run_id: {
                            "stop_requested": True,
                            "docker_confirmed": recorded == reached and recorded is not None,
                            "status": "running",
                        }
                    },
                )
                if recorded is None:
                    daemon.assert_not_called()
                else:
                    daemon.assert_called_once_with(target)
                if recorded == reached and recorded is not None:
                    stop.assert_called_once_with(target, f"fluffle-{run_id}")
                else:
                    stop.assert_not_called()
            self.assertTrue(self.workspace.state.cancel_requested(run_id))

    def test_stop_missing_run_and_execute_duplicate_guard(self) -> None:
        request, runs = self.create()
        with self.assertRaisesRegex(ConfigError, "was not found"):
            self.coordinator.stop(request["id"], "missing")
        self.coordinator._executing.add(request["id"])
        with self.assertRaisesRegex(ConfigError, "already being executed"):
            self.coordinator.execute(request["id"], runs)
        self.coordinator._executing.clear()

    def test_saved_status_prevents_another_process_starting_the_same_run(self) -> None:
        request, runs = self.create()
        with patch("fluffle.grouped.run_review") as launch:
            self.coordinator.store.update_run(request["id"], runs[0]["id"], status="running")
            self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_OK)
            launch.assert_not_called()

    def test_worker_does_not_replace_a_competing_execution_claim(self) -> None:
        request, runs = self.create()

        def replace_claim(*args, **kwargs):
            self.coordinator.store.update_run(
                request["id"], runs[0]["id"], status="running", execution_claim="other-worker"
            )
            raise ConfigError("worker setup stopped")

        with patch("fluffle.grouped.run_review", side_effect=replace_claim):
            self.assertEqual(self.coordinator.execute(request["id"], runs), 1)
        row = self.coordinator.store.runs(request["id"])[0]
        self.assertEqual((row["status"], row["execution_claim"]), ("running", "other-worker"))

    def test_stop_finished_and_pending_without_local_executor(self) -> None:
        request, runs = self.create(["team-a", "team-b"])
        self.assertIsNone(self.coordinator.stop_run("run-unrelated"))
        self.coordinator.store.update_run(request["id"], runs[0]["id"], status="complete")
        with patch("fluffle.grouped.stop_running") as stop:
            result = self.coordinator.stop(request["id"])
        self.assertEqual(
            result, {runs[1]["id"]: {"stop_requested": True, "docker_confirmed": None, "status": "stopped"}}
        )
        stop.assert_not_called()

    def test_group_stop_omits_terminal_runs_and_explicit_stop_reports_status(self) -> None:
        request, runs = self.create(["team-a", "team-b"])
        self.coordinator.store.update_run(request["id"], runs[0]["id"], status="complete")
        with patch("fluffle.grouped.stop_running", return_value=False):
            self.assertEqual(
                self.coordinator.stop(request["id"]),
                {runs[1]["id"]: {"stop_requested": True, "docker_confirmed": None, "status": "stopped"}},
            )
            self.assertEqual(
                self.coordinator.stop(request["id"], runs[0]["id"]),
                {runs[0]["id"]: {"stop_requested": False, "docker_confirmed": None, "status": "complete"}},
            )

    def test_keyboard_interrupt_stops_every_worker_and_marks_pending_results(self) -> None:
        request, runs = self.create(["team-a", "team-b"])

        class StubPool:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def submit(self, *args):
                future = Future()
                future.set_running_or_notify_cancel()

                def run():
                    try:
                        future.set_result(args[0](*args[1:]))
                    except BaseException as exc:
                        future.set_exception(exc)

                threading.Thread(target=run, daemon=True).start()
                return future

        with (
            patch("fluffle.grouped.ThreadPoolExecutor", StubPool),
            patch("fluffle.grouped.as_completed", side_effect=KeyboardInterrupt),
            patch("fluffle.grouped.stop_running", return_value=True) as stop,
            patch("fluffle.grouped.run_review", return_value=EXIT_INTERRUPTED),
        ):
            self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_INTERRUPTED)
        self.assertEqual(stop.call_count, 2)
        self.assertTrue(all(isinstance(call.args[1], docker.DockerTarget) for call in stop.call_args_list))
        self.assertEqual({row["status"] for row in self.coordinator.store.runs(request["id"])}, {"stopped"})

        request, runs = self.create(["team-a", "team-b"])

        class QueuedPool(StubPool):
            def submit(self, *args):
                return Future()

        class UnstartedPool(StubPool):
            def submit(self, *args):
                future = Future()
                future.set_result(None)
                return future

        class FailedPool(StubPool):
            def submit(self, *args):
                future = Future()
                future.set_exception(RuntimeError("worker failed"))
                return future

        with (
            patch("fluffle.grouped.ThreadPoolExecutor", QueuedPool),
            patch("fluffle.grouped.as_completed", side_effect=KeyboardInterrupt),
            patch("fluffle.grouped.stop_running", return_value=True),
        ):
            self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_INTERRUPTED)
        self.assertEqual({row["status"] for row in self.coordinator.store.runs(request["id"])}, {"stopped"})

        request, runs = self.create()
        with (
            patch("fluffle.grouped.ThreadPoolExecutor", UnstartedPool),
            patch("fluffle.grouped.as_completed", side_effect=KeyboardInterrupt),
            patch("fluffle.grouped.stop_running", return_value=True),
        ):
            self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_INTERRUPTED)
        self.assertEqual(self.coordinator.store.runs(request["id"])[0]["status"], "stopped")

        request, runs = self.create()
        with (
            patch("fluffle.grouped.ThreadPoolExecutor", FailedPool),
            patch("fluffle.grouped.as_completed", side_effect=KeyboardInterrupt),
            patch("fluffle.grouped.stop_running", return_value=True),
        ):
            self.assertEqual(self.coordinator.execute(request["id"], runs), 1)
        self.assertEqual(self.coordinator.store.runs(request["id"])[0]["status"], "failure")

    def test_materialize_exit_error_reports_to_stderr_and_preserves_run_results(self) -> None:
        request, runs = self.create()
        materialize = self.coordinator.store.materialize

        @contextmanager
        def fail_after_yield(request_id):
            with materialize(request_id) as repo_path:
                yield repo_path
                raise ConfigError("snapshot cleanup failed")

        def success(*args, **kwargs):
            rid = kwargs["request_id"]
            self.workspace.state.append_run({"request_id": rid, "result": "success"})
            self.workspace.state.write_evidence(rid, {"completion_status": "review_completed"})
            return EXIT_OK

        with (
            patch.object(self.coordinator.store, "materialize", side_effect=fail_after_yield),
            patch("fluffle.grouped.run_review", side_effect=success),
            patch("sys.stderr") as stderr,
        ):
            self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_OK)
        self.assertIn("snapshot cleanup failed", "".join(call.args[0] for call in stderr.write.call_args_list))
        self.assertEqual(self.coordinator.store.runs(request["id"])[0]["status"], "complete")

    def test_keyboard_interrupt_during_materialization_settles_claims(self) -> None:
        request, runs = self.create(["team-a", "team-b"])

        @contextmanager
        def interrupted(_request_id):
            raise KeyboardInterrupt
            yield self.repo

        with patch.object(self.coordinator.store, "materialize", side_effect=interrupted):
            self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_INTERRUPTED)
        self.assertEqual({row["status"] for row in self.coordinator.store.runs(request["id"])}, {"stopped"})

        request, runs = self.create()

        @contextmanager
        def interrupted_after_terminal(request_id):
            self.coordinator.store.update_run(request_id, runs[0]["id"], status="complete", reason="saved result")
            raise KeyboardInterrupt
            yield self.repo

        with patch.object(self.coordinator.store, "materialize", side_effect=interrupted_after_terminal):
            self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_OK)
        row = self.coordinator.store.runs(request["id"])[0]
        self.assertEqual((row["status"], row["reason"]), ("complete", "saved result"))

    def test_partial_claim_failure_settles_all_undispatched_attempts(self) -> None:
        for failure, code, status in ((OSError("claim failed"), 1, "failure"), (KeyboardInterrupt(), 130, "stopped")):
            request, runs = self.create(["team-a", "team-b"])
            update = self.coordinator.store.update_run

            def fail_second(request_id, run_id, *, target=runs[1]["id"], error=failure, save=update, **fields):
                if run_id == target and fields.get("status") == "running":
                    raise error
                return save(request_id, run_id, **fields)

            with (
                patch.object(self.coordinator.store, "update_run", side_effect=fail_second),
                patch("fluffle.grouped.run_review") as review,
            ):
                self.assertEqual(self.coordinator.execute(request["id"], runs), code)
            review.assert_not_called()
            self.assertEqual([row["status"] for row in self.coordinator.store.runs(request["id"])], [status, status])

    def test_target_is_retained_when_claim_write_succeeds_before_interrupt(self) -> None:
        request, runs = self.create()
        update = self.coordinator.store.update_run

        def interrupt_after_claim(request_id, run_id, **fields):
            result = update(request_id, run_id, **fields)
            if fields.get("status") == "running":
                raise KeyboardInterrupt
            return result

        with (
            patch.object(self.coordinator.store, "update_run", side_effect=interrupt_after_claim),
            patch.object(docker, "release_target") as release,
        ):
            self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_INTERRUPTED)
        row = self.coordinator.store.runs(request["id"])[0]
        self.assertEqual(row["status"], "stopped")
        self.assertTrue(row.get("execution_claim"))
        self.assertFalse(row["docker_cleanup_confirmed"])
        release.assert_not_called()

    def test_runner_setup_error_honors_an_accepted_stop(self) -> None:
        request, runs = self.create()
        run_id = runs[0]["id"]

        def stop_then_fail(*args, **kwargs):
            self.workspace.state.request_cancel(run_id)
            raise docker.DockerError("build failed")

        with patch("fluffle.grouped.run_review", side_effect=stop_then_fail):
            self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_INTERRUPTED)
        self.assertEqual(self.coordinator.store.runs(request["id"])[0]["status"], "stopped")
        self.assertFalse(self.workspace.state.cancel_requested(run_id))

    def test_setup_failure_honors_an_accepted_stop(self) -> None:
        request, runs = self.create()
        run_id = runs[0]["id"]

        def stop_then_fail(request_id):
            self.workspace.state.request_cancel(run_id)
            raise OSError("checkout failed")

        with patch.object(self.coordinator.store, "materialize", side_effect=stop_then_fail):
            self.assertEqual(self.coordinator.execute(request["id"], runs), EXIT_INTERRUPTED)
        self.assertEqual(self.coordinator.store.runs(request["id"])[0]["status"], "stopped")
        self.assertFalse(self.workspace.state.cancel_requested(run_id))

    def test_claim_lock_failure_does_not_settle_a_competing_worker(self) -> None:
        request, runs = self.create()
        self.coordinator.store.update_run(
            request["id"], runs[0]["id"], status="running", execution_claim="other-worker"
        )
        transition = self.workspace.state.transition
        with patch.object(self.workspace.state, "transition", side_effect=[OSError("lock unavailable"), transition()]):
            self.assertEqual(self.coordinator.execute(request["id"], runs), 1)
        self.assertEqual(self.coordinator.store.runs(request["id"])[0]["status"], "running")

    def test_setup_failure_does_not_settle_a_competing_claim(self) -> None:
        request, runs = self.create(["team-a", "team-b"])
        self.coordinator.store.update_run(
            request["id"], runs[0]["id"], status="running", execution_claim="other-worker"
        )
        with patch.object(self.coordinator.store, "materialize", side_effect=OSError("setup failed")):
            self.assertEqual(self.coordinator.execute(request["id"], runs), 1)
        first, second = self.coordinator.store.runs(request["id"])
        self.assertEqual(first["status"], "running")
        self.assertEqual(first["execution_claim"], "other-worker")
        self.assertEqual(second["status"], "failure")

    def test_stop_outstanding_omits_a_run_that_finishes_during_the_stop(self) -> None:
        request, runs = self.create()
        complete = [{**runs[0], "status": "complete"}]
        with patch.object(self.coordinator.store, "runs", side_effect=[runs, complete]):
            self.assertEqual(self.coordinator.stop(request["id"]), {})

    def test_stop_signals_active_local_event(self) -> None:
        request, runs = self.create()
        event = threading.Event()
        self.coordinator._cancellations[runs[0]["id"]] = event
        with patch.object(docker, "stop_container", return_value=False):
            self.coordinator.store.update_run(request["id"], runs[0]["id"], status="running")
            self.coordinator.stop(request["id"], runs[0]["id"])
        self.assertTrue(event.is_set())


if __name__ == "__main__":
    unittest.main()

"""`fluffle prune`: one test per artifact type, plus the safety rules that keep history and active work."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import unittest
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from fluffle import docker, retention
from fluffle.config import ConfigError
from fluffle.request_store import RequestStore
from fluffle.state import State, file_lock, utc_iso
from tests.support import Workspace
from tests.test_request_store import git

DAY = 24 * 3600
OLD = time.time() - 40 * DAY


def age(path: Path, when: float = OLD) -> Path:
    # Windows cannot set times on a link itself; tests that create links are POSIX only.
    os.utime(path, (when, when), follow_symlinks=os.utime not in os.supports_follow_symlinks)
    return path


def write(path: Path, text: str = "x", *, old: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return age(path) if old else path


def make_repo(ws: Workspace) -> Path:
    repo = ws.root / "projects/app"
    shutil.rmtree(repo / ".git")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "alice@example.com")
    git(repo, "config", "user.name", "alice-example")
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    return repo


def make_old_request(store: RequestStore, repo: Path, *, local: bool = False, runs: list[dict] | None = None) -> str:
    if local:
        (repo / "tracked.txt").write_text("edited\n", encoding="utf-8")
    request = store.create(repo, "projects/app", local=local, base=None if local else "HEAD")
    record = store.records / request["id"]
    row = json.loads((record / "request.json").read_text(encoding="utf-8"))
    row["created_at_utc"] = utc_iso(OLD)
    (record / "request.json").write_text(json.dumps(row), encoding="utf-8")
    (record / "runs.json").write_text(json.dumps(runs or []), encoding="utf-8")
    age(record / "runs.json")
    return request["id"]


def no_fences():
    return mock.patch.object(retention.docker, "list_fence_containers", return_value=[])


class DurationTests(unittest.TestCase):
    def test_units_and_refusals(self) -> None:
        self.assertEqual(retention.parse_duration("12h"), 12 * 3600)
        self.assertEqual(retention.parse_duration(" 30D "), 30 * DAY)
        self.assertEqual(retention.parse_duration("2w"), 14 * DAY)
        for bad in ("0d", "30", "d", "1y", "-1d", "1.5d", "1234567d"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ConfigError, "12h, 30d or 2w"):
                retention.parse_duration(bad)


class PruneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.state = self.ws.state
        patcher = no_fences()
        self.fences = patcher.start()
        self.addCleanup(patcher.stop)

    def prune(self, **options):
        return retention.prune(self.state, older_than=30 * DAY, **options)

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_reports_are_removed_and_recorded_while_active_and_new_ones_stay(self) -> None:
        folder = self.state.review_dir("team-a")
        old = write(folder / "run-old.txt")
        new = write(folder / "run-new.txt", old=False)
        active = write(folder / "run-active.txt")
        ledger = write(folder / ".ledger")
        hidden = write(folder / ".run-hidden.txt")
        write(self.state.running_dir() / "run-active.json", "{}")
        outside = write(self.ws.base / "outside" / "run-link.txt")
        (folder / "run-link.txt").symlink_to(outside)
        write(self.state.data_dir / "evidence" / "run-old.txt")  # not a report folder
        (self.state.data_dir / "linked-profile").symlink_to(outside.parent, target_is_directory=True)

        result = self.prune()

        tally = result.tallies["reports"]
        self.assertEqual((tally.found, tally.removed), (4, 1))
        self.assertEqual(dict(tally.kept), {retention.NEWER: 1, retention.IN_USE: 1, retention.NOT_REGULAR: 1})
        self.assertFalse(old.exists())
        for kept in (new, active, ledger, hidden, outside):
            self.assertTrue(kept.exists(), kept)
        self.assertEqual(self.state.pruned_runs()["run-old"].keys(), {"report"})
        self.assertEqual(result.failures, 0)

    def test_evidence_is_removed_and_recorded(self) -> None:
        old = write(self.state.data_dir / "evidence" / "run-old.json", "{}")
        new = write(self.state.data_dir / "evidence" / "run-new.json", "{}", old=False)
        self.prune()
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.assertIsNone(self.state.read_evidence("run-old"))
        self.assertIn("evidence", self.state.pruned_runs()["run-old"])

    def test_retained_logs_are_removed_unless_the_run_is_live(self) -> None:
        old = write(self.state.logs_dir() / "run-old.log")
        live = write(self.state.logs_dir() / "run-live.log")
        write(self.state.running_dir() / "run-live.cancel")
        result = self.prune()
        self.assertFalse(old.exists())
        self.assertTrue(live.exists())
        self.assertEqual(result.tallies["logs"].kept[retention.IN_USE], 1)
        self.assertIn("log", self.state.pruned_runs()["run-old"])

    def test_launch_logs_are_removed_without_a_history_record(self) -> None:
        old = write(self.state.root / "launches" / "20260101T000000Z-1-abc.log")
        result = self.prune()
        self.assertFalse(old.exists())
        self.assertEqual(result.tallies["launch logs"].removed, 1)
        self.assertEqual(self.state.pruned_runs(), {})

    def test_launch_logs_stay_while_any_review_is_active(self) -> None:
        # A launch log is named by launch, not by run, so prune cannot tell which one a waiting worker owns.
        old = write(self.state.root / "launches" / "20260101T000000Z-1-abc.log")
        write(self.state.running_dir() / "run-live.json", "{}")
        result = self.prune()
        self.assertTrue(old.exists())
        self.assertEqual(dict(result.tallies["launch logs"].kept), {retention.IN_USE: 1})

    def test_removals_are_recorded_even_when_a_later_stage_fails(self) -> None:
        write(self.state.review_dir("team-a") / "run-old.txt")
        with (
            mock.patch.object(retention.Pruner, "_packs", side_effect=OSError("unreadable cache")),
            self.assertRaises(OSError),
        ):
            self.prune()
        self.assertIn("report", self.state.pruned_runs()["run-old"])

    def test_dry_run_removes_nothing_and_records_nothing(self) -> None:
        report = write(self.state.review_dir("team-a") / "run-old.txt")
        pack = write(self.state.data_dir / ".fluffle-requests" / "packs" / "key.pack")
        target = self.state.root / "docker-targets" / "req-gone" / "run-gone"
        target.mkdir(parents=True)
        age(target)
        fence = docker.FenceContainer("abc", "fluffle-run-gone", OLD)
        self.fences.return_value = [fence]
        with mock.patch.object(retention.docker, "remove_fence_container") as remove:
            result = self.prune(dry_run=True, remove_fences=True)
        remove.assert_not_called()
        self.assertTrue(report.exists() and pack.exists() and target.exists())
        self.assertEqual(
            [result.tallies[name].removed for name in ("reports", "packs", "docker targets", "create fences")],
            [1, 1, 1, 1],
        )
        self.assertTrue(result.dry_run)
        self.assertEqual(self.state.pruned_runs(), {})

    def test_a_removal_failure_is_reported_and_kept(self) -> None:
        write(self.state.review_dir("team-a") / "run-old.txt")
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("denied")):
            result = self.prune()
        self.assertEqual(result.failures, 1)
        self.assertEqual(result.tallies["reports"].kept[retention.FAILED], 1)

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_symlinked_state_folders_are_never_followed(self) -> None:
        outside = self.ws.base / "outside"
        old = write(outside / "run-old.log")
        self.state.logs_dir().symlink_to(outside, target_is_directory=True)
        shutil.rmtree(self.state.data_dir)
        self.state.data_dir.symlink_to(outside, target_is_directory=True)
        result = self.prune()
        self.assertTrue(old.exists())
        self.assertEqual(result.tallies["logs"].found, 0)
        self.assertEqual(result.tallies["reports"].found, 0)

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_a_symlinked_state_root_is_not_followed(self) -> None:
        old = write(self.state.logs_dir() / "run-old.log")
        link = self.ws.base / "state-link"
        link.symlink_to(self.state.root, target_is_directory=True)
        result = retention.prune(State(link), older_than=30 * DAY)
        self.assertTrue(old.exists())
        self.assertEqual(result.tallies["logs"].found, 0)

    def test_a_missing_state_folder_has_nothing_to_prune(self) -> None:
        shutil.rmtree(self.state.root)
        result = self.prune()
        self.assertEqual(sum(tally.found for tally in result.tallies.values()), 0)


class SavedInputTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.state = self.ws.state
        self.repo = make_repo(self.ws)
        self.store = RequestStore(self.state)
        patcher = no_fences()
        patcher.start()
        self.addCleanup(patcher.stop)

    def prune(self, **options):
        return retention.prune(self.state, older_than=30 * DAY, **options)

    def test_old_input_is_pruned_and_history_says_input_expired(self) -> None:
        finished = {"id": "run-done", "profile": "team-a", "status": "complete", "docker_cleanup_confirmed": True}
        request_id = make_old_request(self.store, self.repo, local=True, runs=[finished])
        record = self.store.records / request_id

        result = self.prune()

        self.assertEqual(result.tallies["saved inputs"].removed, 1)
        self.assertFalse((record / "objects.pack").exists())
        self.assertFalse((record / "changes.patch").exists())
        listed = self.store.list()
        self.assertEqual([row["id"] for row in listed], [request_id])
        self.assertIn("input_expired_at", listed[0])
        self.assertEqual(self.store.runs(request_id), [finished])
        with self.assertRaisesRegex(ConfigError, "expired and was pruned"):
            self.store.add_runs(request_id, ["team-a"])
        with self.assertRaisesRegex(ConfigError, "expired and was pruned"):
            self.store.materialize(request_id).__enter__()
        # A second prune does not count expired input again.
        self.assertEqual(self.prune().tallies["saved inputs"].found, 0)

    def test_expired_input_left_by_a_failed_removal_is_removed_later(self) -> None:
        request_id = make_old_request(self.store, self.repo)
        record = self.store.records / request_id
        real_unlink = Path.unlink

        def refuse_pack(path: Path, *args, **kwargs) -> None:
            if path.name == "objects.pack":
                raise PermissionError("denied")
            real_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", refuse_pack):
            self.assertEqual(self.prune().failures, 1)
        self.assertIn("input_expired_at", self.store.read(request_id))
        self.assertTrue((record / "objects.pack").exists())
        # The leftover input is removed by the next prune once the permission is fixed.
        result = self.prune()
        self.assertEqual(result.tallies["saved inputs"].removed, 1)
        self.assertFalse((record / "objects.pack").exists())

    def test_dry_run_keeps_old_input(self) -> None:
        request_id = make_old_request(self.store, self.repo)
        result = self.prune(dry_run=True)
        self.assertEqual(result.tallies["saved inputs"].removed, 1)
        self.assertTrue((self.store.records / request_id / "objects.pack").exists())
        self.assertNotIn("input_expired_at", self.store.read(request_id))

    def test_unfinished_and_recent_requests_keep_their_input(self) -> None:
        pending = {"id": "run-pending", "profile": "team-a", "status": "pending"}
        cleanup = {"id": "run-cleanup", "profile": "team-a", "status": "failure", "worker_pid": 1}
        busy = make_old_request(self.store, self.repo, runs=[pending])
        unclean = make_old_request(self.store, self.repo, runs=[cleanup])
        recent = self.store.create(self.repo, "projects/app", base="HEAD")["id"]
        report = write(self.state.review_dir("team-a") / "run-pending.txt")

        result = self.prune()

        tally = result.tallies["saved inputs"]
        self.assertEqual(dict(tally.kept), {retention.UNFINISHED: 2, retention.NEWER: 1})
        for request_id in (busy, unclean, recent):
            self.assertTrue((self.store.records / request_id / "objects.pack").exists())
        self.assertTrue(report.exists())

    def test_a_request_with_damaged_records_is_left_alone(self) -> None:
        damaged = make_old_request(self.store, self.repo)
        (self.store.records / damaged / "request.json").write_text('{"id":', encoding="utf-8")
        bad_runs = make_old_request(self.store, self.repo)
        (self.store.records / bad_runs / "runs.json").write_text('{"not": "a list"}', encoding="utf-8")
        result = self.prune()
        self.assertEqual(result.tallies["saved inputs"].kept[retention.UNREADABLE], 2)
        self.assertTrue((self.store.records / damaged / "objects.pack").exists())

    def test_requests_without_saved_input_and_stray_entries_are_ignored(self) -> None:
        request_id = make_old_request(self.store, self.repo)
        (self.store.records / request_id / "objects.pack").unlink()
        write(self.store.records / "req-file")
        (self.store.records / "notes").mkdir()
        self.assertEqual(self.prune().tallies["saved inputs"].found, 0)

    def test_a_request_without_runs_or_a_creation_time_uses_now(self) -> None:
        request_id = make_old_request(self.store, self.repo)
        (self.store.records / request_id / "runs.json").unlink()
        record = self.store.records / request_id / "request.json"
        row = json.loads(record.read_text(encoding="utf-8"))
        record.write_text(json.dumps({**row, "created_at_utc": "unknown"}), encoding="utf-8")
        self.assertEqual(self.prune().tallies["saved inputs"].kept[retention.NEWER], 1)

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_archive_must_hold_matching_input_before_it_is_pruned(self) -> None:
        archived = make_old_request(self.store, self.repo)
        changed = make_old_request(self.store, self.repo)
        missing = make_old_request(self.store, self.repo)
        linked = make_old_request(self.store, self.repo)
        no_record = make_old_request(self.store, self.repo)
        files = {}
        for request_id in (archived, changed, linked, no_record):
            pack = self.store.records / request_id / "objects.pack"
            files[f"requests/{request_id}/objects.pack"] = retention._file_record(pack)
            if request_id != no_record:
                files[f"requests/{request_id}/request.json"] = {"sha256": "1" * 64, "size": 1}
        files[f"requests/{changed}/objects.pack"] = {"sha256": "0" * 64, "size": 1}
        link_pack = self.store.records / linked / "objects.pack"
        moved = link_pack.rename(self.ws.base / "linked.pack")
        link_pack.symlink_to(moved)
        write(self.store.records / "req-stray")

        result = self.prune(archive_files=files)

        tally = result.tallies["saved inputs"]
        self.assertEqual((tally.removed, tally.kept[retention.NOT_ARCHIVED]), (1, 4))
        self.assertFalse((self.store.records / archived / "objects.pack").exists())
        for request_id in (changed, missing, no_record):
            self.assertTrue((self.store.records / request_id / "objects.pack").exists())
        self.assertTrue(moved.exists())

    def test_an_unreadable_input_is_not_in_the_archive(self) -> None:
        request_id = make_old_request(self.store, self.repo)
        pack = self.store.records / request_id / "objects.pack"
        files = {
            f"requests/{request_id}/objects.pack": retention._file_record(pack),
            f"requests/{request_id}/request.json": {"sha256": "1" * 64, "size": 1},
        }
        with mock.patch.object(retention, "_file_record", side_effect=OSError("unreadable")):
            result = self.prune(archive_files=files)
        self.assertEqual(result.tallies["saved inputs"].kept[retention.NOT_ARCHIVED], 1)

    def test_an_archive_with_no_saved_requests_keeps_every_input(self) -> None:
        request_id = make_old_request(self.store, self.repo)
        tally = self.prune(archive_files={}).tallies["saved inputs"]
        self.assertEqual((tally.found, tally.removed, dict(tally.kept)), (1, 0, {retention.NOT_ARCHIVED: 1}))
        self.assertTrue((self.store.records / request_id / "objects.pack").exists())
        self.assertNotIn("input_expired_at", self.store.read(request_id))

    def test_unfetched_remote_attempts_keep_their_input(self) -> None:
        waiting = make_old_request(self.store, self.repo)
        fetched = make_old_request(self.store, self.repo)
        outbox = self.state.root / "worker-outbox"
        write(outbox / "run-waiting.json", json.dumps({"request_id": waiting}))
        write(outbox / "run-fetched.json", json.dumps({"request_id": fetched}))
        (self.state.root / "remote-runs" / "run-fetched").mkdir(parents=True)
        write(outbox / "run-broken.json", "{")
        write(outbox / "run-list.json", "[]")
        write(outbox / "run-number.json", json.dumps({"request_id": 5}))
        tally = self.prune().tallies["saved inputs"]
        self.assertEqual((tally.removed, dict(tally.kept)), (1, {retention.UNFINISHED: 1}))
        self.assertTrue((self.store.records / waiting / "objects.pack").exists())
        self.assertFalse((self.store.records / fetched / "objects.pack").exists())

    def test_expiry_failure_keeps_the_input_and_counts_a_failure(self) -> None:
        make_old_request(self.store, self.repo)
        with mock.patch.object(RequestStore, "expire_input", side_effect=OSError("read-only")):
            result = self.prune()
        self.assertEqual(result.failures, 1)
        self.assertEqual(result.tallies["saved inputs"].kept[retention.FAILED], 1)

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_expire_input_removes_a_symlink_but_not_its_target(self) -> None:
        request_id = make_old_request(self.store, self.repo)
        pack = self.store.records / request_id / "objects.pack"
        moved = pack.rename(self.ws.base / "elsewhere.pack")
        pack.symlink_to(moved)
        with file_lock(self.store.lock):
            self.assertEqual(self.store.expire_input(request_id, "2026-01-01T00:00:00Z"), ["objects.pack"])
            # Already expired: the record is not rewritten.
            self.assertEqual(self.store.expire_input(request_id, "2027-01-01T00:00:00Z"), [])
        self.assertTrue(moved.exists())
        self.assertEqual(self.store.read(request_id)["input_expired_at"], "2026-01-01T00:00:00Z")

    def test_an_invalid_expiry_field_marks_the_record_unreadable(self) -> None:
        request_id = make_old_request(self.store, self.repo)
        record = self.store.records / request_id / "request.json"
        row = json.loads(record.read_text(encoding="utf-8"))
        record.write_text(json.dumps({**row, "input_expired_at": 5}), encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "invalid input expiry"):
            self.store.read(request_id)

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_packs_cache_entries_are_removed_unless_a_capture_holds_them(self) -> None:
        cache = self.store.root / "packs"
        cache.mkdir(parents=True, exist_ok=True)
        old = write(cache / "old.pack")
        busy = write(cache / "busy.pack")
        new = write(cache / "new.pack", old=False)
        (cache / "linked.pack").symlink_to(old)
        fail = write(cache / "fail.pack")
        real_unlink = Path.unlink

        def unlink(path: Path, *args, **kwargs):
            if path.name == "fail.pack":
                raise PermissionError("denied")
            return real_unlink(path, *args, **kwargs)

        with file_lock(cache / "busy.lock"), mock.patch.object(Path, "unlink", unlink):
            result = self.prune()

        tally = result.tallies["packs"]
        self.assertEqual(tally.removed, 1)
        self.assertEqual(
            dict(tally.kept),
            {retention.IN_USE: 1, retention.NEWER: 1, retention.NOT_REGULAR: 1, retention.FAILED: 1},
        )
        self.assertFalse(old.exists())
        self.assertTrue(busy.exists() and new.exists() and fail.exists())

    def test_a_pack_rebuilt_while_prune_waited_is_kept(self) -> None:
        cache = self.store.root / "packs"
        cache.mkdir(parents=True, exist_ok=True)
        rebuilt = write(cache / "rebuilt.pack")
        real_lock = retention.file_lock

        @contextmanager
        def lock_after_rebuild(path, timeout=10.0):
            if Path(path).name == "rebuilt.lock":
                rebuilt.write_text("fresh", encoding="utf-8")  # a capture replaced the entry first
            with real_lock(path, timeout=timeout):
                yield

        with mock.patch.object(retention, "file_lock", lock_after_rebuild):
            tally = self.prune().tallies["packs"]
        self.assertEqual((tally.removed, dict(tally.kept)), (0, {retention.NEWER: 1}))
        self.assertEqual(rebuilt.read_text(encoding="utf-8"), "fresh")


class DockerTargetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.state = self.ws.state
        self.repo = make_repo(self.ws)
        self.store = RequestStore(self.state)
        self.targets = self.state.root / "docker-targets"
        patcher = no_fences()
        patcher.start()
        self.addCleanup(patcher.stop)

    def target(self, request_id: str, run_id: str, *, old: bool = True) -> Path:
        path = self.targets / request_id / run_id
        (path / "config").mkdir(parents=True)
        (path / "config" / "key.pem").write_text("material", encoding="utf-8")
        return age(path) if old else path

    def prune(self):
        return retention.prune(self.state, older_than=30 * DAY)

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_targets_go_once_their_attempt_no_longer_needs_docker_recovery(self) -> None:
        done = {"id": "run-done", "profile": "team-a", "status": "complete", "docker_cleanup_confirmed": True}
        pending_cleanup = {"id": "run-unclean", "profile": "team-b", "status": "failure", "worker_pid": 1}
        settled = make_old_request(self.store, self.repo, runs=[done])
        unclean = make_old_request(self.store, self.repo, runs=[pending_cleanup])
        busy = make_old_request(self.store, self.repo, runs=[{"id": "run-busy", "status": "running"}])
        damaged = make_old_request(self.store, self.repo)
        (self.store.records / damaged / "request.json").write_text("[]", encoding="utf-8")
        removed = [self.target(settled, "run-done"), self.target("req-orphan", "run-orphan")]
        kept = [
            self.target(unclean, "run-unclean"),
            self.target(busy, "run-busy"),
            self.target(damaged, "run-x"),
            self.target(settled, "run-new", old=False),
        ]
        (self.targets / settled / "not-a-dir").write_text("", encoding="utf-8")
        age(self.targets / settled / "not-a-dir")
        (self.targets / settled / "bad name!").mkdir()
        (self.targets / "bad name!").mkdir()
        outside = self.ws.base / "outside"
        outside.mkdir()
        (self.targets / "req-linked").symlink_to(outside, target_is_directory=True)

        result = self.prune()

        tally = result.tallies["docker targets"]
        self.assertEqual(tally.removed, 2)
        self.assertEqual(
            dict(tally.kept),
            {retention.UNFINISHED: 2, retention.UNREADABLE: 1, retention.NEWER: 1, retention.NOT_REGULAR: 2},
        )
        for path in removed:
            self.assertFalse(path.exists(), path)
        self.assertFalse((self.targets / "req-orphan").exists())
        for path in kept:
            self.assertTrue(path.exists(), path)
        self.assertTrue(outside.exists())

    def test_a_target_removal_failure_is_counted(self) -> None:
        self.target("req-orphan", "run-orphan")
        with mock.patch.object(retention.shutil, "rmtree", side_effect=PermissionError("denied")):
            result = retention.prune(self.state, older_than=30 * DAY)
        self.assertEqual(result.failures, 1)

    def test_targets_are_pruned_when_no_request_was_ever_saved(self) -> None:
        self.target("req-orphan", "run-orphan")
        result = retention.prune(self.state, older_than=30 * DAY)
        self.assertEqual(result.tallies["docker targets"].removed, 1)


class FenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)

    def test_old_fences_stay_without_confirmation(self) -> None:
        old = docker.FenceContainer("id-old", "fluffle-run-old", OLD)
        with (
            mock.patch.object(retention.docker, "list_fence_containers", return_value=[old]),
            mock.patch.object(retention.docker, "remove_fence_container") as rm,
        ):
            result = retention.prune(self.ws.state, older_than=30 * DAY)
        rm.assert_not_called()
        self.assertEqual(dict(result.tallies["create fences"].kept), {retention.NOT_CONFIRMED: 1})

    def test_old_fences_are_removed_on_the_selected_context(self) -> None:
        old = docker.FenceContainer("id-old", "fluffle-run-old", OLD)
        new = docker.FenceContainer("id-new", "fluffle-run-new", time.time())
        live = docker.FenceContainer("id-live", "fluffle-run-live", OLD)
        stuck = docker.FenceContainer("id-stuck", "fluffle-run-stuck", OLD)
        write(self.ws.state.running_dir() / "run-live.json", "{}")
        with (
            mock.patch.object(retention.docker, "list_fence_containers", return_value=[old, new, live, stuck]) as ls,
            mock.patch.object(
                retention.docker, "remove_fence_container", side_effect=lambda _ctx, fence: fence is old
            ) as rm,
        ):
            result = retention.prune(
                self.ws.state, older_than=30 * DAY, docker_context="ctx-example", remove_fences=True
            )
        ls.assert_called_once_with("ctx-example")
        self.assertEqual([call.args[1] for call in rm.call_args_list], [old, stuck])
        tally = result.tallies["create fences"]
        self.assertEqual(tally.removed, 1)
        self.assertEqual(dict(tally.kept), {retention.NEWER: 1, retention.UNFINISHED: 1, retention.FAILED: 1})
        self.assertEqual(result.failures, 1)

    def test_an_unreadable_docker_context_is_skipped_not_failed(self) -> None:
        with mock.patch.object(retention.docker, "list_fence_containers", return_value=None):
            result = retention.prune(self.ws.state, older_than=30 * DAY)
        self.assertEqual(result.tallies["create fences"].skipped, "Docker context unreadable")
        self.assertEqual(result.failures, 0)


class ArchiveCheckTests(unittest.TestCase):
    def test_plain_archive_is_verified_and_encrypted_needs_an_identity(self) -> None:
        ws = Workspace(self)
        with mock.patch.object(retention.archive, "verify_archive", return_value={"files": {"a": {}}}) as plain:
            self.assertEqual(retention.archived_files(ws.base, None), {"a": {}})
        plain.assert_called_once_with(ws.base)
        with self.assertRaisesRegex(ConfigError, "--identity-file"):
            retention.archived_files(ws.conf, None)
        with mock.patch.object(retention.archive, "verify_encrypted", return_value={"files": {}}) as encrypted:
            self.assertEqual(retention.archived_files(ws.conf, ws.base / "identity"), {})
        encrypted.assert_called_once_with(ws.conf, ws.base / "identity")


class FenceDockerTests(unittest.TestCase):
    def completed(self, code: int, stdout: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], code, stdout, "")

    def test_list_parses_fences_and_skips_malformed_lines(self) -> None:
        output = (
            "id-1\tfluffle-run-1\t2026-01-02 03:04:05 +0000 UTC\n"
            "id-2\tfluffle-run-2\tyesterday\n"
            "only-two\tfields\n"
            "\tfluffle-run-3\t2026-01-02 03:04:05 +0000 UTC\n"
        )
        with mock.patch.object(docker, "_run_captured", return_value=self.completed(0, output)) as run:
            fences = docker.list_fence_containers("ctx-example")
        created = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC).timestamp()
        self.assertEqual(fences, [docker.FenceContainer("id-1", "fluffle-run-1", created)])
        argv = run.call_args.args[0]
        self.assertEqual(argv[:3], ["docker", "--context", "ctx-example"])
        self.assertIn(f"label={docker._CREATE_FENCE_LABEL}=true", argv)
        self.assertIn("status=created", argv)

    def test_list_returns_none_when_docker_cannot_answer(self) -> None:
        with mock.patch.object(docker, "_run_captured", return_value=self.completed(1)):
            self.assertIsNone(docker.list_fence_containers(None))
        with mock.patch.object(docker, "_run_captured", side_effect=docker.DockerError("missing")):
            self.assertIsNone(docker.list_fence_containers(None))

    def test_remove_uses_the_exact_id_without_force(self) -> None:
        fence = docker.FenceContainer("id-1", "fluffle-run-1", OLD)
        target = docker.DockerTarget(Path("/Users/you/config"), "fluffle-run-1")
        with mock.patch.object(docker, "_run_captured", return_value=self.completed(0)) as run:
            self.assertTrue(docker.remove_fence_container(target, fence))
        self.assertEqual(run.call_args.args[0][-3:], ["container", "rm", "id-1"])
        self.assertNotIn("--force", run.call_args.args[0])
        with mock.patch.object(docker, "_run_captured", return_value=self.completed(1)):
            self.assertFalse(docker.remove_fence_container(None, fence))
        with mock.patch.object(docker, "_run_captured", side_effect=subprocess.TimeoutExpired("docker", 30)):
            self.assertFalse(docker.remove_fence_container(None, fence))


class PrunedRecordTests(unittest.TestCase):
    def test_record_merges_and_ignores_damaged_files(self) -> None:
        ws = Workspace(self)
        state = ws.state
        state.record_pruned({"run-1": ["report"]}, "2026-01-01T00:00:00Z")
        state.record_pruned({"run-1": ["log"], "run-2": ["evidence"]}, "2026-01-02T00:00:00Z")
        self.assertEqual(
            state.pruned_runs(),
            {
                "run-1": {"report": "2026-01-01T00:00:00Z", "log": "2026-01-02T00:00:00Z"},
                "run-2": {"evidence": "2026-01-02T00:00:00Z"},
            },
        )
        state.pruned_path().write_text('{"run-1": "not a dict"}', encoding="utf-8")
        self.assertEqual(state.pruned_runs(), {})
        state.pruned_path().write_text("[]", encoding="utf-8")
        self.assertEqual(state.pruned_runs(), {})
        state.pruned_path().write_text("{", encoding="utf-8")
        self.assertEqual(state.pruned_runs(), {})


if __name__ == "__main__":
    unittest.main()

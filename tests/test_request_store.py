from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from fluffle import request_store
from fluffle.config import ConfigError
from fluffle.gitenv import git_checkout_environment
from fluffle.request_store import RequestStore, _retry_windows_file_busy, _shallow_boundary
from fluffle.state import State


class WindowsFileBusyRetryTests(unittest.TestCase):
    def test_other_platforms_run_the_operation_once(self) -> None:
        calls = []

        def operation() -> str:
            calls.append(1)
            raise PermissionError("busy")

        with patch("fluffle.request_store.os.name", "posix"), patch("fluffle.request_store.time.sleep") as sleep:
            with self.assertRaises(PermissionError):
                _retry_windows_file_busy(operation)
        self.assertEqual(len(calls), 1)
        sleep.assert_not_called()

    def test_windows_retries_a_busy_file_until_it_is_free(self) -> None:
        attempts = iter([PermissionError("busy"), PermissionError("busy"), "value"])

        def operation() -> str:
            result = next(attempts)
            if isinstance(result, Exception):
                raise result
            return result

        with patch("fluffle.request_store.os.name", "nt"), patch("fluffle.request_store.time.sleep") as sleep:
            self.assertEqual(_retry_windows_file_busy(operation), "value")
        self.assertEqual(sleep.call_count, 2)

    def test_windows_gives_up_after_the_last_retry(self) -> None:
        calls = []

        def operation() -> str:
            calls.append(1)
            raise PermissionError("busy")

        with patch("fluffle.request_store.os.name", "nt"), patch("fluffle.request_store.time.sleep"):
            with self.assertRaises(PermissionError):
                _retry_windows_file_busy(operation)
        self.assertEqual(len(calls), 50)


def git(path: Path, *args: str, check: bool = True) -> str:
    # The tests build their repositories by cloning local ones, which Fluffle itself never does.
    allowed = {"GIT_ALLOW_PROTOCOL": "file"} if {"clone", "submodule"} & set(args) else {}
    return subprocess.run(
        ["git", "-C", str(path), "-c", "commit.gpgsign=false", *args],
        check=check,
        capture_output=True,
        text=True,
        env={**git_checkout_environment(), "GIT_CONFIG_NOSYSTEM": "1", **allowed},
    ).stdout.strip()


class RequestStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        global_config = self.root / "global-gitconfig"
        global_config.write_text("", encoding="utf-8", newline="\n")
        global_config_patch = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_config)})
        global_config_patch.start()
        self.addCleanup(global_config_patch.stop)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "user@example.com")
        git(self.repo, "config", "user.name", "alice-example")
        (self.repo / "tracked.txt").write_text("base\n", encoding="utf-8", newline="\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "base")
        credentialed_origin = "https://user:" + "secret" + "@github.com/example/repo.git?token=bad"
        git(self.repo, "remote", "add", "origin", credentialed_origin)
        self.store = RequestStore(State(self.root / "state"))

    def test_admission_is_rechecked_after_capture_before_publication(self) -> None:
        def refuse() -> bool:
            (staged,) = self.store.records.glob(".capture-*/input")
            for name in ("objects.pack", "changes.patch", "request.json", "runs.json"):
                self.assertTrue((staged / name).is_file())
            self.assertFalse(list(self.store.records.glob("req-*")))
            return False

        for create in (self.store.create, self.store.create_with_runs):
            with self.subTest(create=create.__name__), self.assertRaisesRegex(ConfigError, "no request was saved"):
                create(self.repo, "example/repo", base="HEAD", local=True, still_admitted=refuse)
            self.assertFalse(list(self.store.records.iterdir()))

    def test_legacy_grouped_data_migrates_without_moving_requests_profile_files(self) -> None:
        state = State(self.root / "migration-state")
        legacy = state.data_dir / "requests"
        (legacy / "records" / "req-example").mkdir(parents=True)
        (legacy / "records" / "req-example" / "request.json").write_text("{}", encoding="utf-8", newline="\n")
        (legacy / "runs").mkdir()
        (legacy / "runs" / "run-example.json").write_text("{}", encoding="utf-8", newline="\n")
        (legacy / "packs").mkdir()
        (legacy / "packs" / "pack-example.pack").write_bytes(b"fixture")
        (legacy / "review.txt").write_text("profile history", encoding="utf-8", newline="\n")

        migrated = RequestStore(state)

        self.assertTrue((migrated.records / "req-example" / "request.json").is_file())
        self.assertTrue((migrated.runs_dir / "run-example.json").is_file())
        self.assertEqual((migrated.root / "packs" / "pack-example.pack").read_bytes(), b"fixture")
        self.assertEqual((legacy / "review.txt").read_text(encoding="utf-8"), "profile history")
        self.assertFalse((legacy / "records").exists())

    def test_legacy_migration_ignores_missing_or_profile_only_directory(self) -> None:
        state = State(self.root / "empty-migration-state")
        legacy = state.data_dir / "requests"
        legacy.mkdir(parents=True)
        (legacy / "run-report.txt").write_text("profile history", encoding="utf-8", newline="\n")
        migrated = RequestStore(state)
        self.assertFalse(migrated.root.exists())
        self.assertEqual((legacy / "run-report.txt").read_text(encoding="utf-8"), "profile history")

    def test_legacy_migration_refuses_conflicting_store_entries(self) -> None:
        state = State(self.root / "conflicting-migration-state")
        legacy = state.data_dir / "requests"
        (legacy / "records").mkdir(parents=True)
        (legacy / "records" / "legacy.json").write_text("{}", encoding="utf-8", newline="\n")
        destination = state.data_dir / ".fluffle-requests" / "records"
        destination.mkdir(parents=True)
        with self.assertRaisesRegex(ConfigError, "Both legacy and current"):
            RequestStore(state)
        self.assertTrue((legacy / "records" / "legacy.json").is_file())

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_first_request_creates_private_state_under_a_permissive_umask(self) -> None:
        previous = os.umask(0)
        self.addCleanup(os.umask, previous)
        state = State(self.root / "fresh-state")
        store = RequestStore(state)
        request = store.create(self.repo, "example/repo", base="HEAD")
        for directory in (state.root, store.root, store.records, store.root / "packs"):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700, directory)
        self.assertEqual((store.records / request["id"] / "request.json").stat().st_mode & 0o777, 0o600)

    def test_add_runs_rejects_duplicate_profiles(self) -> None:
        request = self.store.create(self.repo, "example/repo", base="HEAD")
        with self.assertRaisesRegex(ConfigError, "Choose each profile only once"):
            self.store.add_runs(request["id"], ["team-a", "team-a"])

    def test_create_with_runs_rejects_duplicate_profiles_before_publishing(self) -> None:
        with self.assertRaisesRegex(ConfigError, "Choose each profile only once"):
            self.store.create(self.repo, "example/repo", base="HEAD", profiles=["team-a", "team-a"])
        self.assertEqual(self.store.list(), [])

    def test_create_rejects_git_replacement_refs(self) -> None:
        (self.repo / "tracked.txt").write_text("replacement\n", encoding="utf-8", newline="\n")
        git(self.repo, "add", "tracked.txt")
        git(self.repo, "commit", "-qm", "replacement")
        replacement = git(self.repo, "rev-parse", "HEAD")
        original = git(self.repo, "rev-parse", "HEAD^")
        git(self.repo, "replace", replacement, original)
        with self.assertRaisesRegex(ConfigError, "replacement refs"):
            self.store.create(self.repo, "example/repo", base="HEAD")
        self.assertEqual(self.store.list(), [])

    def test_add_runs_blocks_a_terminal_attempt_with_unconfirmed_cleanup(self) -> None:
        request, (attempt,) = self.store.create_with_runs(self.repo, "example/repo", base="HEAD", profiles=["team-a"])
        self.store.update_run(
            request["id"], attempt["id"], status="failure", execution_claim="claimed", docker_cleanup_confirmed=False
        )
        with self.assertRaisesRegex(ConfigError, "unconfirmed Docker cleanup"):
            self.store.add_runs(request["id"], ["team-a"])

    def test_untracked_nested_repository_is_rejected_when_included(self) -> None:
        nested = self.repo / "nested"
        nested.mkdir()
        git(nested, "init", "-q")
        git(nested, "config", "user.email", "user@example.com")
        git(nested, "config", "user.name", "alice-example")
        (nested / "contents.txt").write_text("private nested contents\n", encoding="utf-8", newline="\n")
        git(nested, "add", ".")
        git(nested, "commit", "-qm", "nested")
        with self.assertRaisesRegex(ConfigError, "untracked nested Git repository"):
            self.store.create(self.repo, "example/repo", base="HEAD", local=True, include_untracked=True)

    def test_a_repository_in_the_place_of_a_tracked_file_is_not_saved(self) -> None:
        (self.repo / "tracked.txt").unlink()
        git(self.repo, "init", "-q", str(self.repo / "tracked.txt"))
        identity = ("-c", "user.name=alice-example", "-c", "user.email=user@example.com")
        git(self.repo / "tracked.txt", *identity, "commit", "-q", "--allow-empty", "-m", "private")
        for include_untracked in (False, True):
            with self.subTest(include_untracked), self.assertRaisesRegex(ConfigError, "nested Git repository"):
                self.store.create(
                    self.repo, "example/repo", base="HEAD", local=True, include_untracked=include_untracked
                )
        self.assertEqual(self.store.list(), [])

    def test_a_repository_left_at_a_deleted_submodule_is_not_saved(self) -> None:
        nested = self.repo / "nested"
        git(self.repo, "init", "-q", str(nested))
        identity = ("-c", "user.name=alice-example", "-c", "user.email=user@example.com")
        git(nested, *identity, "commit", "-q", "--allow-empty", "-m", "private")
        git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{'a' * 40},nested")
        git(self.repo, "commit", "-qm", "submodule")
        git(self.repo, "update-index", "--force-remove", "nested")
        with self.assertRaisesRegex(ConfigError, "untracked nested Git repository"):
            self.store.create(self.repo, "example/repo", base="HEAD", local=True, include_untracked=True)
        self.assertEqual(self.store.list(), [])
        # Without untracked files, the deletion itself is saved.
        self.store.create(self.repo, "example/repo", base="HEAD", local=True)

    def test_create_read_list_and_materialize_local_patch(self) -> None:
        (self.repo / "tracked.txt").write_text("changed\n", encoding="utf-8", newline="\n")
        (self.repo / "new.txt").write_text("new\n", encoding="utf-8", newline="\n")
        request = self.store.create(self.repo, "fallback", base="main", local=True, include_untracked=True)
        self.assertEqual(request["repository"], "fallback")
        self.assertEqual(request["provider_origin"], "https://github.com/example/repo")
        self.assertIsNotNone(request["patch_sha256"])
        stored = self.store.read(request["id"])
        self.assertEqual({key: stored[key] for key in request}, request)
        self.assertEqual(self.store.list()[0]["id"], request["id"])
        (self.repo / "tracked.txt").write_text("edited after capture\n", encoding="utf-8", newline="\n")
        (self.repo / "new.txt").unlink()
        with self.store.materialize(request["id"]) as restored:
            self.assertEqual((restored / "tracked.txt").read_text(), "changed\n")
            self.assertEqual((restored / "new.txt").read_text(), "new\n")
            self.assertEqual(git(restored, "diff", "--cached", "--name-only"), "new.txt\ntracked.txt")
            self.assertEqual(git(restored, "branch", "--show-current"), git(self.repo, "branch", "--show-current"))
        self.assertNotIn("pack", stored)
        self.assertNotIn("patch", stored)
        self.assertNotIn("source_path", stored)

    def test_list_skips_invalid_json_and_wrong_shaped_records_with_named_warnings(self) -> None:
        older = self.store.create(self.repo, "example/older", base="HEAD")
        invalid_json = self.store.create(self.repo, "example/invalid-json", base="HEAD")
        wrong_shape = self.store.create(self.repo, "example/wrong-shape", base="HEAD")
        missing_field = self.store.create(self.repo, "example/missing", base="HEAD")
        mismatched_id = self.store.create(self.repo, "example/mismatched", base="HEAD")
        wrong_type = self.store.create(self.repo, "example/wrong-type", base="HEAD")
        wrong_text_field = self.store.create(self.repo, "example/wrong-text-field", base="HEAD")
        wrong_scope_flag = self.store.create(self.repo, "example/wrong-scope-flag", base="HEAD")
        wrong_checksum = self.store.create(self.repo, "example/wrong-checksum", base="HEAD")
        unreadable = self.store.create(self.repo, "example/unreadable", base="HEAD")
        invalid_encoding = self.store.create(self.repo, "example/invalid-encoding", base="HEAD")
        oversized_integer = self.store.create(self.repo, "example/oversized-integer", base="HEAD")
        deeply_nested = self.store.create(self.repo, "example/deeply-nested", base="HEAD")
        newer = self.store.create(self.repo, "example/newer", base="HEAD")

        for request, created in ((older, "2026-01-01T00:00:00Z"), (newer, "2026-02-01T00:00:00Z")):
            path = self.store.records / request["id"] / "request.json"
            path.write_text(
                json.dumps({**self.store._read(request["id"]), "created_at_utc": created}), encoding="utf-8"
            )
        (self.store.records / invalid_json["id"] / "request.json").write_text("{truncated", encoding="utf-8")
        (self.store.records / wrong_shape["id"] / "request.json").write_text("[]", encoding="utf-8")
        missing_path = self.store.records / missing_field["id"] / "request.json"
        missing_path.write_text(json.dumps({"id": missing_field["id"]}), encoding="utf-8")
        mismatched_path = self.store.records / mismatched_id["id"] / "request.json"
        mismatched_path.write_text(json.dumps({**self.store._read(mismatched_id["id"]), "id": "req-other"}))
        wrong_type_path = self.store.records / wrong_type["id"] / "request.json"
        wrong_type_path.write_text(json.dumps({**self.store._read(wrong_type["id"]), "local": 1}), encoding="utf-8")
        wrong_text_path = self.store.records / wrong_text_field["id"] / "request.json"
        wrong_text_path.write_text(
            json.dumps({**self.store._read(wrong_text_field["id"]), "repository": []}), encoding="utf-8"
        )
        wrong_flag_path = self.store.records / wrong_scope_flag["id"] / "request.json"
        wrong_flag_path.write_text(
            json.dumps({**self.store._read(wrong_scope_flag["id"]), "include_untracked": 1}), encoding="utf-8"
        )
        wrong_checksum_path = self.store.records / wrong_checksum["id"] / "request.json"
        wrong_checksum_path.write_text(
            json.dumps({**self.store._read(wrong_checksum["id"]), "patch_sha256": []}), encoding="utf-8"
        )
        (self.store.records / invalid_encoding["id"] / "request.json").write_bytes(b"\xff")
        huge_integer_path = self.store.records / oversized_integer["id"] / "request.json"
        huge_integer_path.write_text('{"value":' + ("9" * 5000) + "}", encoding="utf-8")
        (self.store.records / deeply_nested["id"] / "request.json").write_text("[" * 1500 + "0" + "]" * 1500)
        unreadable_path = self.store.records / unreadable["id"] / "request.json"
        original_read_text = Path.read_text

        def read_text(path: Path, *args, **kwargs):
            if path == unreadable_path:
                raise PermissionError("private path detail")
            return original_read_text(path, *args, **kwargs)

        with patch.object(Path, "read_text", read_text):
            warnings = []
            rows = self.store.list(on_invalid=warnings.append)

        self.assertEqual([row["id"] for row in rows], [newer["id"], older["id"]])
        self.assertEqual(
            sorted(warnings),
            sorted(
                [
                    f"Skipping invalid saved request {request['id']}/request.json."
                    for request in (
                        invalid_json,
                        wrong_shape,
                        missing_field,
                        mismatched_id,
                        wrong_type,
                        wrong_text_field,
                        wrong_scope_flag,
                        wrong_checksum,
                        unreadable,
                        invalid_encoding,
                        oversized_integer,
                        deeply_nested,
                    )
                ]
            ),
        )
        self.assertNotIn("private path detail", " ".join(warnings))

        (self.store.records / invalid_json["id"] / "request.json").write_text("{truncated", encoding="utf-8")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.store.list()
        self.assertIn(invalid_json["id"], stderr.getvalue())

    def test_identical_revisions_reuse_pack_with_independent_patches(self) -> None:
        first = self.store.create(self.repo, "example/repo", base="HEAD")
        (self.repo / "tracked.txt").write_text("saved edit\n", encoding="utf-8", newline="\n")
        with patch("fluffle.request_store.subprocess.run", wraps=subprocess.run) as run:
            second = self.store.create(self.repo, "example/repo", base="HEAD", local=True)
        self.assertFalse(any("pack-objects" in call.args[0] for call in run.call_args_list))
        first_pack = self.store.records / first["id"] / "objects.pack"
        second_pack = self.store.records / second["id"] / "objects.pack"
        self.assertTrue(first_pack.samefile(second_pack))
        for path in (self.store.root / "packs").glob("*.pack"):
            path.unlink()
        self.repo.rename(self.root / "renamed")
        with self.store.materialize(first["id"]) as restored:
            self.assertEqual((restored / "tracked.txt").read_text(encoding="utf-8"), "base\n")
        with self.store.materialize(second["id"]) as restored:
            self.assertEqual((restored / "tracked.txt").read_text(encoding="utf-8"), "saved edit\n")

    def test_pack_is_copied_on_a_filesystem_without_hard_links(self) -> None:
        with patch("fluffle.request_store.os.link", side_effect=OSError("hard links unavailable")):
            request = self.store.create(self.repo, "example/repo", base="HEAD")
        with self.store.materialize(request["id"]) as restored:
            self.assertEqual(git(restored, "rev-parse", "HEAD"), request["head"])

    def test_corrupt_cached_pack_is_rebuilt_without_rewriting_saved_input(self) -> None:
        first = self.store.create(self.repo, "example/repo", base="HEAD")
        cache = next((self.store.root / "packs").glob("*.pack"))
        pack = bytearray(cache.read_bytes())
        pack[-1] ^= 1
        cache.write_bytes(pack)
        second = self.store.create(self.repo, "example/repo", base="HEAD")
        self.assertEqual((self.store.records / first["id"] / "objects.pack").read_bytes(), pack)
        with self.store.materialize(second["id"]) as restored:
            self.assertEqual(git(restored, "rev-parse", "HEAD"), second["head"])

    def test_saved_pack_must_match_request_digest(self) -> None:
        request = self.store.create(self.repo, "example/repo", base="HEAD")
        metadata = self.store.records / request["id"] / "request.json"
        row = json.loads(metadata.read_text())
        row["pack_sha256"] = hashlib.sha256(b"different input").hexdigest()
        metadata.write_text(json.dumps(row))
        with (
            self.assertRaisesRegex(ConfigError, "Git pack does not match the request"),
            self.store.materialize(request["id"]),
        ):
            self.fail("restored a different pack")

    def test_pack_truncated_during_verification_reports_an_error(self) -> None:
        path = self.root / "truncated.pack"
        path.write_bytes(b"PACK" + b"\0" * 8)
        with (
            patch.object(request_store.os, "fstat", return_value=os.stat_result((0, 0, 0, 0, 0, 0, 100, 0, 0, 0))),
            self.assertRaisesRegex(ConfigError, "pack was truncated"),
        ):
            request_store._pack_digest(path, "sha1")

    def test_racy_index_timestamp_cannot_hide_same_size_edit(self) -> None:
        path = self.repo / "tracked.txt"
        stamp = 1_700_000_000_000_000_000
        os.utime(path, ns=(stamp, stamp))
        git(self.repo, "config", "core.trustctime", "false")
        git(self.repo, "update-index", "--refresh")
        path.write_text("edit\n", encoding="utf-8", newline="\n")
        os.utime(path, ns=(stamp, stamp))
        os.utime(self.repo / ".git" / "index", ns=(stamp, stamp))

        request = self.store.create(self.repo, "example/repo", base="HEAD", local=True)

        with self.store.materialize(request["id"]) as restored:
            self.assertEqual((restored / "tracked.txt").read_bytes(), b"edit\n")

    def test_local_capture_refuses_entries_git_can_skip(self) -> None:
        for flag in ("skip-worktree", "assume-unchanged"):
            with self.subTest(flag=flag):
                git(self.repo, "update-index", f"--{flag}", "tracked.txt")
                with self.assertRaisesRegex(ConfigError, "Git index hides worktree changes"):
                    self.store.create(self.repo, "example/repo", base="HEAD", local=True)
                git(self.repo, "update-index", f"--no-{flag}", "tracked.txt")

    def test_transfer_launch_changes_only_selected_pending_attempts(self) -> None:
        request = self.store.create(self.repo, "example/repo", base="HEAD", profiles=["team-a", "team-b", "team-c"])
        first, second, third = self.store.runs(request["id"])
        self.store.update_run(request["id"], second["id"], status="stopped")
        self.store.transfer_launch(request["id"], {first["id"], second["id"]}, os.getpid() + 1)
        transferred, stopped, untouched = self.store.runs(request["id"])
        self.assertEqual(transferred["launch_pid"], os.getpid() + 1)
        self.assertEqual(stopped["launch_pid"], os.getpid())
        self.assertEqual(untouched, third)

    def test_patch_prefixes_override_noprefix_and_restore_whitespace_exactly(self) -> None:
        git(self.repo, "config", "diff.noprefix", "true")
        (self.repo / "tracked.txt").write_text("changed with trailing spaces  \n", encoding="utf-8", newline="\n")
        request = self.store.create(self.repo, "example/repo", base="HEAD", local=True)
        patch_file = self.store.records / request["id"] / "changes.patch"
        self.assertIn(b"diff --git a/tracked.txt b/tracked.txt", patch_file.read_bytes())
        self.assertIn(b"+changed with trailing spaces  ", patch_file.read_bytes())

        global_config = self.root / "gitconfig"
        global_config.write_text("[apply]\n\twhitespace = fix\n", encoding="utf-8", newline="\n")
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_config)}):
            with self.store.materialize(request["id"]) as restored:
                self.assertEqual((restored / "tracked.txt").read_bytes(), b"changed with trailing spaces  \n")

    def test_restore_keeps_exact_bytes_when_autocrlf_is_enabled(self) -> None:
        (self.repo / "tracked.txt").write_text("changed\n", encoding="utf-8", newline="\n")
        request = self.store.create(self.repo, "example/repo", base="HEAD", local=True)
        global_config = self.root / "autocrlf-gitconfig"
        global_config.write_text("[core]\n\tautocrlf = true\n", encoding="utf-8", newline="\n")
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_config)}):
            with self.store.materialize(request["id"]) as restored:
                self.assertEqual((restored / "tracked.txt").read_bytes(), b"changed\n")

    def test_restore_ignores_host_attributes_and_keeps_saved_attributes(self) -> None:
        (self.repo / ".gitattributes").write_bytes(b"saved.txt text eol=crlf\n")
        (self.repo / "saved.txt").write_bytes(b"saved\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "saved attributes")
        request = self.store.create(self.repo, "example/repo", base="HEAD", local=False)
        config = self.root / "xdg"
        (config / "git").mkdir(parents=True)
        (config / "git" / "attributes").write_bytes(b"tracked.txt text eol=crlf\n")
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config)}):
            with self.store.materialize(request["id"]) as restored:
                self.assertEqual((restored / "tracked.txt").read_bytes(), b"base\n")
                self.assertEqual((restored / "saved.txt").read_bytes(), b"saved\r\n")

    def test_restore_uses_and_cleans_the_configured_checkout_root(self) -> None:
        request = self.store.create(self.repo, "example/repo", base="HEAD")
        checkout_root = self.root / "checkouts"
        checkout_root.mkdir()
        store = RequestStore(self.store.state, checkout_root=checkout_root)
        with store.materialize(request["id"]) as restored:
            self.assertEqual(restored.parent.parent, checkout_root)
            self.assertEqual((restored / "tracked.txt").read_bytes(), b"base\n")
        self.assertEqual(list(checkout_root.iterdir()), [])

    def test_capture_is_discarded_if_head_moves_before_publish(self) -> None:
        original_run = subprocess.run
        moved = False

        def move_during_pack(args: list[str], **kwargs: object) -> subprocess.CompletedProcess:
            nonlocal moved
            result = original_run(args, **kwargs)
            if "pack-objects" in args and not moved:
                moved = True
                (self.repo / "tracked.txt").write_text("moved\n", encoding="utf-8", newline="\n")
                git(self.repo, "add", "tracked.txt")
                git(self.repo, "commit", "-qm", "moved")
            return result

        with patch("fluffle.request_store.subprocess.run", side_effect=move_during_pack):
            with self.assertRaisesRegex(ConfigError, "checkout moved"):
                self.store.create(self.repo, "example/repo", base="HEAD", local=True)
        self.assertEqual(list(self.store.records.glob("req-*")), [])

    def test_local_capture_rejects_worktree_changes_during_capture(self) -> None:
        (self.repo / "tracked.txt").write_text("first edit\n", encoding="utf-8", newline="\n")
        capture = self.store._capture_patch
        calls = 0

        def edit_during_capture(repo, original, include_untracked):
            nonlocal calls
            result = capture(repo, original, include_untracked)
            calls += 1
            if calls == 1:
                (self.repo / "tracked.txt").write_text("second edit\n", encoding="utf-8", newline="\n")
            return result

        with (
            patch.object(self.store, "_capture_patch", side_effect=edit_during_capture),
            self.assertRaisesRegex(ConfigError, "Local changes moved"),
        ):
            self.store.create(self.repo, "example/repo", base="HEAD", local=True)
        self.assertEqual(self.store.list(), [])

    def test_committed_request_and_run_records(self) -> None:
        request = self.store.create(self.repo, "example/repo", base="main", github_account="alice-example")
        original = self.store.records / request["id"] / "request.json"
        self.assertEqual(json.loads(original.read_text())["github_account"], "alice-example")
        self.assertIsNone(request["patch_sha256"])
        runs = self.store.add_runs(request["id"], ["team-a", "team-b"])
        self.assertEqual([r["status"] for r in runs], ["pending", "pending"])
        updated = self.store.update_run(request["id"], runs[0]["id"], status="complete", reason="done")
        self.assertEqual(updated["status"], "complete")
        self.assertEqual(self.store.runs(request["id"])[0]["reason"], "done")

    def test_saved_base_branch_does_not_overwrite_matching_source_branch(self) -> None:
        base = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-qb", "fluffle-base")
        path = self.repo / "tracked.txt"
        path.write_text("new head\n", encoding="utf-8", newline="\n")
        git(self.repo, "commit", "-qam", "new head")
        head = git(self.repo, "rev-parse", "HEAD")
        request = self.store.create(self.repo, "example/repo", base=base)
        with self.store.materialize(request["id"]) as restored:
            self.assertEqual(git(restored, "config", "coderabbit.baseBranch"), "fluffle-base-commit")
            self.assertEqual(git(restored, "rev-parse", "origin/HEAD"), base)
            self.assertEqual(git(restored, "rev-parse", "HEAD"), head)

    def test_saved_base_branch_avoids_namespace_collision_with_source_branch(self) -> None:
        base = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-qb", "fluffle-base/topic")
        request = self.store.create(self.repo, "example/repo", base=base)
        with self.store.materialize(request["id"]) as restored:
            self.assertEqual(git(restored, "config", "coderabbit.baseBranch"), "fluffle-base-commit")
            self.assertEqual(git(restored, "rev-parse", "origin/HEAD"), base)
            self.assertEqual(git(restored, "branch", "--show-current"), "fluffle-base/topic")

    def test_patch_capture_uses_temporary_objects_for_linked_worktree(self) -> None:
        linked = self.root / "linked"
        git(self.repo, "worktree", "add", "-qb", "linked-branch", str(linked), "HEAD")
        object_dir = Path(git(linked, "rev-parse", "--path-format=absolute", "--git-path", "objects"))
        before = {path.relative_to(object_dir) for path in object_dir.rglob("*") if path.is_file()}
        (linked / "tracked.txt").write_text("linked edit\n", encoding="utf-8", newline="\n")
        request = self.store.create(linked, "example/repo", base="HEAD", local=True)
        after = {path.relative_to(object_dir) for path in object_dir.rglob("*") if path.is_file()}
        self.assertEqual(after, before)
        with self.store.materialize(request["id"]) as restored:
            self.assertEqual((restored / "tracked.txt").read_text(), "linked edit\n")

    def test_a_git_that_cannot_name_its_files_saves_nothing(self) -> None:
        late = subprocess.TimeoutExpired("git", 60)
        with patch.object(request_store, "git_path", side_effect=late):
            with self.assertRaisesRegex(ConfigError, "could not read repository for review request"):
                self.store.create(self.repo, "example/repo", base="HEAD", local=True)
        self.assertEqual(self.store.list(), [])

    @unittest.skipIf(os.name == "nt", "Windows does not allow these names")
    def test_local_edits_are_saved_from_a_folder_with_an_unusual_name(self) -> None:
        unusual = self.root / 'a "b" \\ c: Zoë '
        git(self.repo, "clone", "-q", str(self.repo), str(unusual))
        (unusual / "tracked.txt").write_text("unusual edit\n", encoding="utf-8", newline="\n")
        request = self.store.create(unusual, "example/repo", base="HEAD", local=True)
        with self.store.materialize(request["id"]) as restored:
            self.assertEqual((restored / "tracked.txt").read_text(), "unusual edit\n")

    def test_patch_uses_explicit_unified_context(self) -> None:
        git(self.repo, "config", "diff.context", "0")
        (self.repo / "tracked.txt").write_text("before\nbase\nafter\n", encoding="utf-8", newline="\n")
        git(self.repo, "add", "tracked.txt")
        git(self.repo, "commit", "-qm", "context")
        (self.repo / "tracked.txt").write_text("before\nchanged\nafter\n", encoding="utf-8", newline="\n")
        request = self.store.create(self.repo, "example/repo", base="HEAD", local=True)
        patch_data = (self.store.records / request["id"] / "changes.patch").read_bytes()
        self.assertIn(b" before", patch_data)
        self.assertIn(b" after", patch_data)

    def test_invalid_and_unknown_ids_and_checksum(self) -> None:
        with self.assertRaises(ConfigError):
            self.store.read("../escape")
        with self.assertRaisesRegex(ConfigError, "unknown request"):
            self.store.read("req-unknown")
        (self.repo / "tracked.txt").write_text("patch\n", encoding="utf-8", newline="\n")
        request = self.store.create(self.repo, "example/repo", base="main", local=True)
        path = self.store.records / request["id"] / "changes.patch"
        path.write_bytes(b"invalid")
        with self.assertRaisesRegex(ConfigError, "checksum"):
            with self.store.materialize(request["id"]):
                pass

    def test_deleted_checkout_and_branch_movement(self) -> None:
        request = self.store.create(self.repo, "example/repo", base="HEAD")
        original_head = request["head"]
        (self.repo / "tracked.txt").write_text("moved\n", encoding="utf-8", newline="\n")
        git(self.repo, "add", "tracked.txt")
        git(self.repo, "commit", "-qm", "later")

        self.repo.rename(self.root / "former-checkout")
        with self.store.materialize(request["id"]) as restored:
            self.assertEqual(git(restored, "rev-parse", "HEAD"), original_head)
            self.assertEqual((restored / "tracked.txt").read_text(), "base\n")

    def test_staged_addition_is_saved_without_untracked_scope(self) -> None:
        (self.repo / "staged file.txt").write_text("staged\n", encoding="utf-8", newline="\n")
        (self.repo / "loose.txt").write_text("loose\n", encoding="utf-8", newline="\n")
        git(self.repo, "add", "staged file.txt")
        request = self.store.create(self.repo, "example/repo", base="HEAD", local=True)
        with self.store.materialize(request["id"]) as restored:
            self.assertTrue((restored / "staged file.txt").exists())
            self.assertFalse((restored / "loose.txt").exists())

    def test_save_local_scope_without_a_remote_and_validate_its_flags(self) -> None:
        git(self.repo, "remote", "remove", "origin")
        with self.assertRaisesRegex(ConfigError, "only together with local edits"):
            self.store.create(self.repo, "example/repo", base="HEAD", include_untracked=True)
        request = self.store.create(self.repo, "example/repo", base="HEAD", local=True)
        with self.store.materialize(request["id"]) as restored:
            self.assertEqual(git(restored, "remote"), "")
            self.assertEqual(git(restored, "status", "--porcelain"), "")
        (self.repo / ".git" / "index").write_bytes(b"corrupt")
        with self.assertRaisesRegex(ConfigError, "could not read repository|save local changes"):
            self.store.create(self.repo, "example/repo", base="HEAD", local=True)

    def test_unresolved_git_index_conflict_is_refused(self) -> None:
        path = self.repo / "tracked.txt"
        git(self.repo, "checkout", "-qb", "other")
        path.write_text("other\n", encoding="utf-8", newline="\n")
        git(self.repo, "commit", "-qam", "other")
        git(self.repo, "checkout", "-q", "main")
        path.write_text("main\n", encoding="utf-8", newline="\n")
        git(self.repo, "commit", "-qam", "main")
        git(self.repo, "merge", "other", check=False)
        with self.assertRaisesRegex(ConfigError, "Resolve Git index conflicts"):
            self.store.create(self.repo, "example/repo", base="HEAD", local=True)

    def test_shallow_history_is_still_readable_in_the_saved_checkout(self) -> None:
        path = self.repo / "tracked.txt"
        for content in ("first", "second"):
            path.write_text(content, encoding="utf-8", newline="\n")
            git(self.repo, "commit", "-qam", content)
        shallow = self.root / "shallow"
        git(
            self.root,
            "-c",
            "protocol.file.allow=always",
            "clone",
            "-q",
            "--depth=2",
            self.repo.resolve().as_uri(),
            str(shallow),
        )
        request = self.store.create(shallow, "shallow", base="HEAD^")
        with self.store.materialize(request["id"]) as restored:
            self.assertEqual(git(restored, "rev-parse", "--is-shallow-repository"), "true")
            self.assertEqual(git(restored, "rev-list", "--count", "HEAD"), "2")
            self.assertEqual(git(restored, "rev-parse", "HEAD^"), request["base"])

    def test_pack_uses_captured_boundary_when_a_fetch_changes_and_restores_it(self) -> None:
        path = self.repo / "tracked.txt"
        for content in ("first", "second", "third"):
            path.write_text(content, encoding="utf-8", newline="\n")
            git(self.repo, "commit", "-qam", content)
        shallow = self.root / "shallow"
        git(
            self.root,
            "-c",
            "protocol.file.allow=always",
            "clone",
            "-q",
            "--depth=3",
            self.repo.resolve().as_uri(),
            str(shallow),
        )
        boundary = shallow / ".git" / "shallow"
        captured = boundary.read_bytes()
        newer = (git(shallow, "rev-parse", "HEAD^") + "\n").encode("ascii")
        original_run = subprocess.run

        def change_boundary_during_pack(args: list[str], **kwargs: object) -> subprocess.CompletedProcess:
            if "pack-objects" not in args:
                return original_run(args, **kwargs)
            boundary.write_bytes(newer)
            try:
                return original_run(args, **kwargs)
            finally:
                boundary.write_bytes(captured)

        with patch("fluffle.request_store.subprocess.run", side_effect=change_boundary_during_pack):
            request = self.store.create(shallow, "shallow", base="HEAD^")
        with self.store.materialize(request["id"]) as restored:
            self.assertEqual(git(restored, "rev-list", "--count", "HEAD"), "3")
            self.assertEqual((restored / ".git" / "shallow").read_bytes(), captured)

    def test_shallow_boundary_rejects_an_unreadable_file(self) -> None:
        with (
            patch("fluffle.request_store._git", side_effect=["true", str(self.root / "missing-shallow")]),
            self.assertRaisesRegex(ConfigError, "could not read the repository's shallow boundary"),
        ):
            _shallow_boundary(self.repo)

    def test_shallow_boundary_change_before_pack_is_refused(self) -> None:
        with (
            patch("fluffle.request_store._shallow_boundary", side_effect=["", "changed"]),
            self.assertRaisesRegex(ConfigError, "shallow checkout changed"),
        ):
            self.store.create(self.repo, "example/repo", base="HEAD")
        self.assertEqual(self.store.list(), [])

    def test_shallow_boundary_change_after_pack_generation_is_refused(self) -> None:
        with (
            patch("fluffle.request_store._shallow_boundary", side_effect=["", "", "changed"]),
            self.assertRaisesRegex(ConfigError, "shallow checkout changed"),
        ):
            self.store.create(self.repo, "example/repo", base="HEAD")
        self.assertEqual(list((self.store.root / "packs").glob("*.pack")), [])

    def test_shallow_boundary_change_after_pack_link_is_refused(self) -> None:
        with (
            patch("fluffle.request_store._shallow_boundary", side_effect=["", "", "", "changed"]),
            self.assertRaisesRegex(ConfigError, "shallow checkout changed"),
        ):
            self.store.create(self.repo, "example/repo", base="HEAD")
        self.assertEqual(self.store.list(), [])

    def test_shallow_boundary_change_before_publish_is_refused(self) -> None:
        with (
            patch("fluffle.request_store._shallow_boundary", side_effect=["", "", "", "", "changed"]),
            self.assertRaisesRegex(ConfigError, "shallow checkout changed"),
        ):
            self.store.create(self.repo, "example/repo", base="HEAD")
        self.assertEqual(self.store.list(), [])

    def test_request_and_initial_attempts_are_published_together(self) -> None:
        write = self.store._write

        def fail_runs(path, value):
            if path.name == "runs.json":
                raise OSError("write failed")
            write(path, value)

        with patch.object(self.store, "_write", side_effect=fail_runs), self.assertRaisesRegex(OSError, "write failed"):
            self.store.create(self.repo, "example/repo", base="HEAD", profiles=["team-a"])
        self.assertEqual(self.store.list(), [])
        request = self.store.create(self.repo, "example/repo", base="HEAD", profiles=["team-a", "team-b"])
        self.assertEqual([row["profile"] for row in self.store.runs(request["id"])], ["team-a", "team-b"])

    def test_earlier_grouped_run_record_can_still_be_read(self) -> None:
        request = self.store.create(self.repo, "example/repo", base="HEAD", profiles=["team-a"])
        original = self.store.records / request["id"] / "runs.json"
        self.store.runs_dir.mkdir()
        original.rename(self.store.runs_dir / f"{request['id']}.json")
        self.assertEqual(self.store.runs(request["id"])[0]["profile"], "team-a")
        self.assertEqual(self.store.runs("some-unknown-request"), [])

    def test_state_inside_checkout_is_refused_before_local_capture(self) -> None:
        store = RequestStore(State(self.repo / "local-state"))
        with self.assertRaisesRegex(ConfigError, "Move the Fluffle state directory"):
            store.create(self.repo, "example/repo", base="HEAD", local=True, include_untracked=True)

    def test_bad_base_ref(self) -> None:
        with self.assertRaisesRegex(ConfigError, "resolve request base"):
            self.store.create(self.repo, "example/repo", base="--bad-ref")

    def test_empty_or_blank_base_is_rejected(self) -> None:
        for base in ("", "   "):
            with self.subTest(base=base), self.assertRaisesRegex(ConfigError, "non-empty base"):
                self.store.create(self.repo, "example/repo", base=base)

    def test_nul_base_is_rejected(self) -> None:
        with self.assertRaisesRegex(ConfigError, "cannot contain a NUL"):
            self.store.create(self.repo, "example/repo", base="HEAD\0bad")

    def test_local_only_restore_points_synthetic_base_at_saved_head(self) -> None:
        base = git(self.repo, "rev-parse", "HEAD")
        (self.repo / "tracked.txt").write_text("later\n", encoding="utf-8", newline="\n")
        git(self.repo, "commit", "-qam", "later")
        head = git(self.repo, "rev-parse", "HEAD")
        request = self.store.create(self.repo, "example/repo", base="missing-ref", local=True)
        self.assertEqual(request["base"], head)
        path = self.store.records / request["id"] / "request.json"
        legacy = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(legacy["base"], head)
        legacy["base"] = base
        self.store._write(path, legacy)
        self.assertEqual(self.store.read(request["id"])["base"], head)
        self.assertEqual(self.store.list()[0]["base"], head)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["base"], base)
        with self.store.materialize(request["id"]) as restored:
            self.assertEqual(git(restored, "config", "coderabbit.baseBranch"), "fluffle-base")
            self.assertEqual(git(restored, "rev-parse", "origin/fluffle-base"), head)
            self.assertEqual(git(restored, "rev-parse", "HEAD"), head)

    def test_local_capture_rejects_a_checkout_that_switches_away_and_back(self) -> None:
        head = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "-qb", "other")
        (self.repo / "tracked.txt").write_text("other\n", encoding="utf-8", newline="\n")
        git(self.repo, "commit", "-qam", "other")
        git(self.repo, "checkout", "-q", "main")
        capture = self.store._capture_patch

        def switch_during_capture(repo, original, include_untracked):
            git(self.repo, "checkout", "-q", "other")
            result = capture(repo, original, include_untracked)
            git(self.repo, "checkout", "-q", "main")
            return result

        with (
            patch.object(self.store, "_capture_patch", side_effect=switch_during_capture),
            self.assertRaisesRegex(ConfigError, "checkout moved"),
        ):
            self.store.create(self.repo, "example/repo", base=head, local=True)
        self.assertEqual(self.store.list(), [])

    def test_local_capture_requires_a_readable_index(self) -> None:
        (self.repo / ".git" / "index").unlink()
        with self.assertRaisesRegex(ConfigError, "Could not read the source Git index"):
            self.store.create(self.repo, "example/repo", base="HEAD", local=True)

    def test_restore_ignores_configured_checkout_hooks(self) -> None:
        request = self.store.create(self.repo, "example/repo", base="HEAD")
        hooks = self.root / "hooks"
        hooks.mkdir()
        hook = hooks / "post-checkout"
        hook.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8", newline="\n")
        hook.chmod(0o700)
        config = self.root / "git-config"
        git(self.repo, "config", "--file", str(config), "core.hooksPath", str(hooks))
        with patch.dict("os.environ", {"GIT_CONFIG_GLOBAL": str(config)}):
            with self.store.materialize(request["id"]) as restored:
                self.assertEqual(git(restored, "rev-parse", "HEAD"), request["head"])
                self.assertEqual(Path(git(restored, "config", "--local", "core.hooksPath")).name, "disabled-hooks")

    def test_restore_ignores_repository_local_git_environment(self) -> None:
        request = self.store.create(self.repo, "example/repo", base="HEAD")
        with patch.dict(os.environ, {"GIT_DIR": str(self.repo / ".git"), "GIT_WORK_TREE": str(self.repo)}):
            with self.store.materialize(request["id"]) as restored:
                from fluffle.request_store import _git

                self.assertEqual(
                    Path(_git(restored, "rev-parse", "--show-toplevel").strip()).resolve(), restored.resolve()
                )

    def test_detached_head_is_restored_detached_and_origin_has_no_credentials(self) -> None:
        head = git(self.repo, "rev-parse", "HEAD")
        git(self.repo, "checkout", "--detach", "-q", head)
        request = self.store.create(self.repo, "relative/repo", base="HEAD")
        self.assertEqual(request["repository"], "relative/repo")
        self.assertEqual(request["provider_origin"], "https://github.com/example/repo")
        with self.store.materialize(request["id"]) as restored:
            self.assertEqual(git(restored, "status", "--porcelain"), "")
            self.assertEqual(git(restored, "remote", "get-url", "origin"), "https://github.com/example/repo")
            self.assertEqual(git(restored, "symbolic-ref", "-q", "HEAD", check=False), "")

    def test_unknown_run(self) -> None:
        request = self.store.create(self.repo, "example/repo", base="main")
        with self.assertRaisesRegex(ConfigError, "unknown run"):
            self.store.update_run(request["id"], "run-unknown", status="complete")

    def test_second_run_can_be_updated_and_retry_ids_are_validated(self) -> None:
        request = self.store.create(self.repo, "example/repo", base="HEAD")
        rows = self.store.add_runs(request["id"], ["one", "two"])
        self.store.update_run(request["id"], rows[1]["id"], status="complete")
        self.assertEqual(self.store.runs(request["id"])[1]["status"], "complete")
        with self.assertRaisesRegex(ConfigError, "Profile one already has an attempt in progress"):
            self.store.add_runs(request["id"], ["two", "one"])
        self.assertEqual(len(self.store.runs(request["id"])), 2)
        self.assertEqual(self.store.add_runs(request["id"], ["two"])[0]["profile"], "two")
        with self.assertRaisesRegex(ConfigError, "invalid.*id"):
            self.store.add_runs(request["id"], ["one"], retry_of="../bad")

    def test_restore_rejects_invalid_patch_with_valid_checksum(self) -> None:

        request = self.store.create(self.repo, "example/repo", base="HEAD", local=True)
        directory = self.store.records / request["id"]
        path = directory / "request.json"
        row = json.loads(path.read_text())
        (directory / "changes.patch").write_bytes(b"invalid")
        row["patch_sha256"] = hashlib.sha256(b"invalid").hexdigest()
        path.write_text(json.dumps(row))
        with self.assertRaisesRegex(ConfigError, "restore request Git objects or patch"):
            with self.store.materialize(request["id"]):
                pass

    def test_git_failures_are_reported(self) -> None:
        from fluffle.request_store import _git, _resolve_commit

        with patch("fluffle.request_store.subprocess.run", side_effect=OSError("missing git")):
            with self.assertRaisesRegex(ConfigError, "could not read repository"):
                _git(self.repo, "status")
        error = subprocess.CalledProcessError(2, ["git"], stderr=b"bad")
        with patch("fluffle.request_store.subprocess.run", side_effect=error):
            with self.assertRaisesRegex(ConfigError, "bad"):
                _git(self.repo, "status")
        error = subprocess.CalledProcessError(1, ["git"], stderr=b"invalid ref")
        with patch("fluffle.request_store.subprocess.run", side_effect=error):
            with self.assertRaisesRegex(ConfigError, "invalid ref"):
                _resolve_commit(self.repo, "bad")

    def test_invalid_branch_name_falls_back_to_detached(self) -> None:
        from fluffle.request_store import _git as real_git

        def fake_git(repo: Path, *args: str, check: bool = True) -> str:
            if args[:2] == ("check-ref-format", "--branch"):
                return ""
            return real_git(repo, *args, check=check)

        with patch("fluffle.request_store._git", side_effect=fake_git):
            request = self.store.create(self.repo, "example/repo", base="HEAD")
        with self.store.materialize(request["id"]) as restored:
            self.assertEqual(git(restored, "symbolic-ref", "-q", "HEAD", check=False), "")

    def test_ssh_origin_and_object_pack_failure(self) -> None:
        ssh_origin = "git" + "@github.com:example/repo.git"
        git(self.repo, "remote", "set-url", "origin", ssh_origin)
        request = self.store.create(self.repo, "example/repo", base="HEAD")
        self.assertEqual(request["provider_origin"], "https://github.com/example/repo")
        real_run = subprocess.run

        def fail_pack(args: list[str], **kwargs: object) -> subprocess.CompletedProcess:
            if "pack-objects" in args:
                raise subprocess.CalledProcessError(1, args)
            return real_run(args, **kwargs)

        with patch("fluffle.request_store.subprocess.run", side_effect=fail_pack):
            with self.assertRaisesRegex(ConfigError, "could not capture request Git objects"):
                self.store.create(self.repo, "example/other", base="HEAD")

    def test_malformed_http_origin_is_unavailable(self) -> None:
        for origin in ("https://[invalid/example/repo.git", "https:///example/repo.git"):
            with self.subTest(origin=origin):
                git(self.repo, "remote", "set-url", "origin", origin)
                request = self.store.create(self.repo, "example/repo", base="HEAD")
                self.assertEqual(request["provider_origin"], "")

    def test_staged_gitlink_pointer_is_preserved_and_diff_ignores_config(self) -> None:
        subrepo = self.root / "subrepo"
        subrepo.mkdir()
        git(subrepo, "init", "-q", "-b", "main")
        git(subrepo, "config", "user.email", "user@example.com")
        git(subrepo, "config", "user.name", "alice-example")
        (subrepo / "file.txt").write_text("one\n", encoding="utf-8", newline="\n")
        git(subrepo, "add", ".")
        git(subrepo, "commit", "-qm", "one")
        first = git(subrepo, "rev-parse", "HEAD")
        (subrepo / "file.txt").write_text("two\n", encoding="utf-8", newline="\n")
        git(subrepo, "commit", "-qam", "two")
        staged = git(subrepo, "rev-parse", "HEAD")
        (subrepo / "file.txt").write_text("three\n", encoding="utf-8", newline="\n")
        git(subrepo, "commit", "-qam", "three")

        git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(subrepo), "nested")
        git(self.repo, "-C", "nested", "checkout", "-q", first)
        git(self.repo, "add", "nested")
        git(self.repo, "commit", "-qm", "add submodule")
        git(self.repo, "update-index", "--cacheinfo", f"160000,{staged},nested")
        git(self.repo, "-C", "nested", "checkout", "-q", "main")
        git(self.repo, "config", "diff.ignoreSubmodules", "all")
        git(self.repo, "config", "diff.submodule", "log")

        request = self.store.create(self.repo, "example/repo", base="HEAD", local=True)
        patch_data = (self.store.records / request["id"] / "changes.patch").read_bytes()
        self.assertIn(staged.encode(), patch_data)
        self.assertNotIn(git(subrepo, "rev-parse", "HEAD").encode(), patch_data)
        with self.store.materialize(request["id"]) as restored:
            self.assertEqual(git(restored, "ls-files", "--stage", "nested").split()[1], staged)

        git(self.repo, "update-index", "--cacheinfo", f"160000,{first},nested")
        unstaged = self.store.create(self.repo, "example/repo", base="HEAD", local=True)
        with self.store.materialize(unstaged["id"]) as restored:
            actual = git(restored, "ls-files", "--stage", "nested").split()[1]
            self.assertEqual(actual, git(subrepo, "rev-parse", "HEAD"))

    def test_content_a_request_cannot_restore_is_refused_before_saving(self) -> None:
        subrepo = self.root / "sub"
        subrepo.mkdir()
        git(subrepo, "init", "-q", "-b", "main")
        git(subrepo, "config", "user.email", "user@example.com")
        git(subrepo, "config", "user.name", "alice-example")
        (subrepo / "file.txt").write_text("one\n", encoding="utf-8", newline="\n")
        git(subrepo, "add", ".")
        git(subrepo, "commit", "-qm", "one")
        git(self.repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(subrepo), "nested")
        git(self.repo, "commit", "-qm", "add submodule")
        nested = self.repo / "nested"

        (nested / "scratch.txt").write_text("untracked\n", encoding="utf-8", newline="\n")
        self.store.create(self.repo, "example/repo", base="HEAD", local=True)
        with self.assertRaisesRegex(ConfigError, "inside submodules"):
            self.store.create(self.repo, "example/repo", base="HEAD", local=True, include_untracked=True)
        (nested / "file.txt").write_text("edited\n", encoding="utf-8", newline="\n")
        with self.assertRaisesRegex(ConfigError, "inside submodules"):
            self.store.create(self.repo, "example/repo", base="HEAD", local=True)
        self.store.create(self.repo, "example/repo", base="HEAD")

        (self.repo / ".gitattributes").write_text(
            "*.bin filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8", newline="\n"
        )
        git(nested, "checkout", "--", "file.txt")
        (nested / "scratch.txt").unlink()
        (self.repo / "local.bin").write_bytes(b"untracked")
        self.store.create(self.repo, "example/repo", base="HEAD", local=True)
        with self.assertRaisesRegex(ConfigError, "Git LFS"):
            self.store.create(self.repo, "example/repo", base="HEAD", local=True, include_untracked=True)
        (self.repo / "local.bin").unlink()
        (self.repo / "asset.bin").write_bytes(b"pointer")
        git(self.repo, "add", ".gitattributes", "asset.bin")
        git(self.repo, "commit", "-qm", "lfs asset")
        with self.assertRaisesRegex(ConfigError, "Git LFS"):
            self.store.create(self.repo, "example/repo", base="HEAD")
        self.assertEqual(len(self.store.list()), 3)

    def test_local_capture_io_failure_is_reported(self) -> None:
        (self.repo / "tracked.txt").write_text("changed\n", encoding="utf-8", newline="\n")
        with (
            patch("fluffle.request_store.shutil.copyfile", side_effect=OSError("disk full")),
            self.assertRaisesRegex(ConfigError, "could not save local changes for review: disk full"),
        ):
            self.store.create(self.repo, "example/repo", base="HEAD", local=True)

    def test_empty_saved_pack_is_rejected(self) -> None:

        request = self.store.create(self.repo, "example/repo", base="HEAD")
        path = self.store.records / request["id"] / "objects.pack"
        path.write_bytes(b"")
        with self.assertRaisesRegex(ConfigError, "Git pack has an invalid header"):
            with self.store.materialize(request["id"]):
                pass


class ReviewFixTests(unittest.TestCase):
    def setUp(self) -> None:
        # Fixture commits must not run the developer's global hooks or signing configuration.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        empty_global = Path(tmp.name) / "global-gitconfig"
        empty_global.write_text("", encoding="utf-8", newline="\n")
        env = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(empty_global)})
        env.start()
        self.addCleanup(env.stop)

    def test_lfs_word_in_a_gitattributes_comment_does_not_refuse_the_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            git(repo, "init")
            (repo / ".gitattributes").write_text("# filter=lfs is not enabled here\n", encoding="utf-8")
            git(repo, "add", ".gitattributes")
            git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "base")
            revision = git(repo, "rev-parse", "HEAD")
            request_store._reject_uncapturable_content(repo, (revision,), local=False, include_untracked=False)

    def test_a_real_lfs_attribute_still_refuses_the_request(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            git(repo, "init")
            (repo / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")
            git(repo, "add", ".gitattributes")
            git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "base")
            revision = git(repo, "rev-parse", "HEAD")
            with self.assertRaises(ConfigError):
                request_store._reject_uncapturable_content(repo, (revision,), local=False, include_untracked=False)

    def test_a_failed_write_removes_its_temp_file_and_raises_the_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = RequestStore(State(Path(tmp) / "write-state"))
            target = store.root / "item.json"
            with patch.object(request_store.os, "replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    store._write(target, {"a": 1})
            self.assertEqual(list(target.parent.glob(".tmp-*")), [])
            self.assertFalse(target.exists())

    def test_migration_accepts_an_entry_another_process_moved_into_the_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = State(Path(tmp) / "race-state")
            legacy = state.data_dir / "requests"
            (legacy / "records").mkdir(parents=True)
            (legacy / "runs").mkdir()
            real_replace = Path.replace
            current = state.data_dir / ".fluffle-requests"

            def another_process_moves_runs_in(path: Path, target: Path) -> Path:
                if path.name == "records":
                    real_replace(legacy / "runs", current / "runs")
                return real_replace(path, target)

            with patch.object(Path, "replace", autospec=True, side_effect=another_process_moves_runs_in):
                store = RequestStore(state)
            self.assertTrue((store.root / "records").is_dir())
            self.assertTrue((store.root / "runs").is_dir())

    def test_migration_refuses_an_entry_that_reached_neither_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = State(Path(tmp) / "lost-state")
            legacy = state.data_dir / "requests"
            (legacy / "records").mkdir(parents=True)
            (legacy / "runs").mkdir()
            real_replace = Path.replace

            def another_process_moves_runs_elsewhere(path: Path, target: Path) -> Path:
                if path.name == "records":
                    real_replace(legacy / "runs", state.data_dir / "moved-elsewhere")
                return real_replace(path, target)

            with patch.object(Path, "replace", autospec=True, side_effect=another_process_moves_runs_elsewhere):
                with self.assertRaisesRegex(ConfigError, "left the state folder"):
                    RequestStore(state)

    def test_migration_continues_when_a_completed_rename_reports_its_source_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = State(Path(tmp) / "gone-state")
            legacy = state.data_dir / "requests"
            (legacy / "records").mkdir(parents=True)
            real_replace = Path.replace

            def moved_then_reported_missing(path: Path, target: Path) -> Path:
                real_replace(path, target)  # the other process's rename completes first
                raise FileNotFoundError(str(path))

            with patch.object(Path, "replace", autospec=True, side_effect=moved_then_reported_missing):
                store = RequestStore(state)
            self.assertTrue((store.root / "records").is_dir())

    def test_migration_refuses_an_unrelated_directory_at_the_destination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = State(Path(tmp) / "unrelated-state")
            legacy = state.data_dir / "requests"
            (legacy / "records").mkdir(parents=True)
            current = state.data_dir / ".fluffle-requests"

            def fresh_directory_appears(path: Path, target: Path) -> Path:
                (current / "records").mkdir(parents=True)
                raise FileNotFoundError(str(path))

            with patch.object(Path, "replace", autospec=True, side_effect=fresh_directory_appears):
                with self.assertRaisesRegex(ConfigError, "left the state folder"):
                    RequestStore(state)

    def test_migration_refuses_a_rename_that_loses_its_source_and_creates_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = State(Path(tmp) / "vanished-state")
            legacy = state.data_dir / "requests"
            (legacy / "records").mkdir(parents=True)

            def vanished(path: Path, target: Path) -> Path:
                raise FileNotFoundError(str(path))

            with patch.object(Path, "replace", autospec=True, side_effect=vanished):
                with self.assertRaisesRegex(ConfigError, "left the state folder"):
                    RequestStore(state)

    def test_an_uninspectable_legacy_entry_stops_migration_instead_of_being_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = State(Path(tmp) / "denied-state")
            legacy = state.data_dir / "requests"
            (legacy / "records").mkdir(parents=True)
            real_stat = Path.stat

            def denied(path: Path, *args: object, **kwargs: object) -> object:
                if path.name == "records":
                    raise PermissionError(13, "Permission denied")
                return real_stat(path, *args, **kwargs)

            with patch.object(Path, "stat", autospec=True, side_effect=denied):
                with self.assertRaisesRegex(ConfigError, "cannot inspect legacy grouped request data"):
                    RequestStore(state)

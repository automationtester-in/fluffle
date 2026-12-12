from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fluffle.archive import (
    _beneath,
    _identity,
    _relative_file,
    _unlocked,
    copy_checkout,
    create_archive,
    create_encrypted_archive,
    read_artifact,
    read_encrypted_artifact,
    replay_encrypted_request,
    replay_request,
    verify_archive,
    verify_encrypted_archive,
)
from fluffle.config import ConfigError
from fluffle.request_store import RequestStore
from tests.support import Workspace


class ArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workspace = Workspace(self)
        state = self.workspace.state
        state.runs_csv.parent.mkdir(parents=True, exist_ok=True)
        state.runs_csv.write_text(
            "request_id,started_at_utc,finished_at_utc,profile,repository,branch,output_path,exit_code,result\n"
            "run-1,,,team-a,example/repo,main,run-1.txt,0,ok\n",
            encoding="utf-8",
        )
        state.review_dir("team-a").mkdir(parents=True, exist_ok=True)
        (state.review_dir("team-a") / "run-1.txt").write_text("report", encoding="utf-8")
        (state.root / "logs").mkdir()
        (state.root / "logs" / "run-1.log").write_text("log", encoding="utf-8")
        (state.data_dir / "evidence").mkdir()
        (state.data_dir / "evidence" / "run-1.json").write_text("{}", encoding="utf-8")
        state.auth_home("team-a").mkdir(parents=True, exist_ok=True)
        (state.auth_home("team-a") / "credentials.json").write_text("credential", encoding="utf-8")
        self.tmp = tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve())
        self.addCleanup(self.tmp.cleanup)
        self.archive = Path(self.tmp.name) / "archive"

    def symlink(self, path: Path, target: Path, *, target_is_directory: bool = False) -> None:
        try:
            path.symlink_to(target, target_is_directory=target_is_directory)
        except OSError as exc:
            self.skipTest(f"symbolic links are unavailable: {exc}")

    def test_snapshot_allowlist_and_checksum_verification(self) -> None:
        create_archive(self.workspace.state, self.archive)
        manifest = verify_archive(self.archive)
        self.assertIn("data/runs.csv", manifest["files"])
        self.assertIn("data/team-a/run-1.txt", manifest["files"])
        self.assertIn("logs/run-1.log", manifest["files"])
        self.assertIn("data/evidence/run-1.json", manifest["files"])
        self.assertFalse((self.archive / "secrets/team-a/home/credentials.json").exists())

    def test_archive_uses_one_index_snapshot_and_accepts_underscore_profiles(self) -> None:
        state = self.workspace.state
        state.ensure_profile("_team")
        (state.review_dir("_team") / "run-special.txt").write_text("from underscore profile", encoding="utf-8")
        with state.runs_csv.open("a", encoding="utf-8") as output:
            output.write("run-special,,,_team,example/repo,main,run-special.txt,0,ok\n")
        raw = state.runs_csv.read_bytes()
        original_read = Path.read_bytes

        def read_then_append(path):
            value = original_read(path)
            if path == state.runs_csv:
                with path.open("a", encoding="utf-8") as output:
                    output.write("run-late,,,team-a,example/repo,main,run-late.txt,0,ok\n")
            return value

        with patch.object(Path, "read_bytes", read_then_append):
            create_archive(state, self.archive)
        self.assertEqual((self.archive / "data/runs.csv").read_bytes(), raw)
        self.assertEqual(read_artifact(self.archive, "run-special", "report"), "from underscore profile")

    def test_opens_local_and_remote_artifacts_without_importing_state(self) -> None:
        remote = self.workspace.state.root / "remote-runs" / "run-remote"
        remote.mkdir(parents=True)
        (remote / "report.txt").write_text("remote finding", encoding="utf-8")
        create_archive(self.workspace.state, self.archive)
        for run_id, artifact, result in (
            ("run-1", "report", "report"),
            ("run-1", "log", "log"),
            ("run-1", "evidence", "{}"),
            ("run-remote", "report", "remote finding"),
        ):
            self.assertEqual(read_artifact(self.archive, run_id, artifact), result)
        with self.assertRaisesRegex(ConfigError, "valid run ID"):
            read_artifact(self.archive, "../wrong", "report")
        for artifact in ("report", "log", "evidence"):
            with self.assertRaisesRegex(ConfigError, "no unique"):
                read_artifact(self.archive, "run-missing", artifact)

    def test_reads_an_indexed_report_with_a_historical_filename(self) -> None:
        state = self.workspace.state
        report = state.review_dir("team-a") / "old-report.txt"
        report.write_text("historical report", encoding="utf-8")
        with state.runs_csv.open("a", encoding="utf-8") as index:
            index.write("run-old,,,team-a,example/repo,main,C:/example/old-report.txt,0,ok\n")
            index.write("run-other,,,team-a,example/repo,main,run-old.txt,0,ok\n")
            (report.parent / "run-old.txt").write_text("unrelated report", encoding="utf-8")
            index.write("run-old,,,team-a,example/repo,main,missing.txt,0,ok\n")
        create_archive(state, self.archive)
        self.assertEqual(read_artifact(self.archive, "run-old", "report"), "historical report")

    def test_failed_index_decode_reports_a_config_error(self) -> None:
        create_archive(self.workspace.state, self.archive)
        with (
            patch("fluffle.archive._read_verified_artifact", return_value=b"\xff"),
            self.assertRaisesRegex(ConfigError, "archived run index"),
        ):
            read_artifact(self.archive, "run-old", "report")

    def test_missing_report_with_no_index(self) -> None:
        self.workspace.state.runs_csv.unlink()
        create_archive(self.workspace.state, self.archive)
        with self.assertRaisesRegex(ConfigError, "no unique report"):
            read_artifact(self.archive, "run-old", "report")

    def test_artifact_modified_after_initial_verification_is_rejected(self) -> None:
        create_archive(self.workspace.state, self.archive)
        manifest = verify_archive(self.archive)
        (self.archive / "logs" / "run-1.log").write_text("changed", encoding="utf-8")
        with (
            patch("fluffle.archive.verify_archive", return_value=manifest),
            self.assertRaisesRegex(ConfigError, "changed"),
        ):
            read_artifact(self.archive, "run-1", "log")

    def test_archive_skips_malformed_request_metadata_and_verifies_replay_copy(self) -> None:
        request = self._make_request()
        records = RequestStore(self.workspace.state).records
        for request_id, content in (("req-wrong", '{"id":"req-mismatch"}'), ("req-bad", "invalid json")):
            directory = records / request_id
            directory.mkdir()
            (directory / "request.json").write_text(content, encoding="utf-8")
            (directory / "runs.json").write_text("[]", encoding="utf-8")
        create_archive(self.workspace.state, self.archive, include_requests=True)
        manifest = verify_archive(self.archive)
        self.assertNotIn("requests/req-wrong/request.json", manifest["files"])
        self.assertNotIn("requests/req-bad/request.json", manifest["files"])
        archived_metadata = json.loads((self.archive / "requests" / request["id"] / "request.json").read_text())
        source_metadata = json.loads((records / request["id"] / "request.json").read_text())
        self.assertEqual(archived_metadata["pack_sha256"], source_metadata["pack_sha256"])
        (self.archive / "requests" / request["id"] / "objects.pack").write_bytes(b"changed since verification")
        with (
            patch("fluffle.archive.verify_archive", return_value=manifest),
            self.assertRaisesRegex(ConfigError, "changed during restore"),
            replay_request(self.archive, request["id"]),
        ):
            self.fail("restored input after it changed")

    def test_remote_allowlist_and_sanitized_request_metadata(self) -> None:
        remote = self.workspace.state.root / "remote-runs" / "run-remote"
        remote.mkdir(parents=True)
        for name in ("report.txt", "run.log", "evidence.json", "result.json", "token.txt"):
            (remote / name).write_text("synthetic", encoding="utf-8")
        request = self._make_request()
        record = RequestStore(self.workspace.state).records / request["id"]
        raw = json.loads((record / "runs.json").read_text(encoding="utf-8"))
        raw[0].update({"worker_pid": 123, "docker_config": "sensitive"})
        (record / "runs.json").write_text(json.dumps(raw), encoding="utf-8")
        source = json.loads((record / "request.json").read_text(encoding="utf-8"))
        source["private_field"] = "sensitive"
        source["github_account"] = "alice-example"
        (record / "request.json").write_text(json.dumps(source), encoding="utf-8")
        create_archive(self.workspace.state, self.archive)
        files = verify_archive(self.archive)["files"]
        self.assertIn("remote-runs/run-remote/result.json", files)
        self.assertNotIn("remote-runs/run-remote/token.txt", files)
        clean_request = json.loads((self.archive / f"requests/{request['id']}/request.json").read_text())
        clean_run = json.loads((self.archive / f"requests/{request['id']}/runs.json").read_text())[0]
        self.assertNotIn("private_field", clean_request)
        self.assertEqual(clean_request["github_account"], "alice-example")
        self.assertNotIn("worker_pid", clean_run)
        self.assertNotIn(f"requests/{request['id']}/objects.pack", files)
        self.assertNotIn(f"requests/{request['id']}/changes.patch", files)

    def _make_request(self):
        repo = self.workspace.root / "projects/app"
        gitconfig = Path(self.tmp.name) / "global-gitconfig"
        gitconfig.write_text("", encoding="utf-8")
        env = {**os.environ, "GIT_CONFIG_GLOBAL": str(gitconfig)}

        def git(*args: str) -> str:
            return subprocess.run(
                ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env
            ).stdout.strip()

        git("init", "-q", "-b", "main")
        git("config", "user.email", "user@example.com")
        git("config", "user.name", "alice-example")
        (repo / "tracked.txt").write_text("base input\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-qm", "base")
        (repo / "tracked.txt").write_text("saved review input\n", encoding="utf-8")
        return RequestStore(self.workspace.state).create(
            repo, "example/repo", base="HEAD", profiles=["team-a"], local=True
        )

    def test_rejects_existing_destination_and_tampering(self) -> None:
        create_archive(self.workspace.state, self.archive)
        with self.assertRaises(ConfigError):
            create_archive(self.workspace.state, self.archive)
        (self.archive / "logs/run-1.log").write_text("changed", encoding="utf-8")
        with self.assertRaises(ConfigError):
            verify_archive(self.archive)

    def test_archive_manifest_validation_errors(self) -> None:
        create_archive(self.workspace.state, self.archive)
        cases = [
            "{",
            json.dumps({"format": "other", "version": 1, "files": {}}),
            json.dumps({"format": "fluffle-archive", "version": 1, "files": []}),
        ]
        for manifest in cases:
            (self.archive / "manifest.json").write_text(manifest, encoding="utf-8")
            with self.assertRaises(ConfigError):
                verify_archive(self.archive)
        create_archive(self.workspace.state, Path(self.tmp.name) / "valid-again")
        valid = Path(self.tmp.name) / "valid-again"
        data = json.loads((valid / "manifest.json").read_text(encoding="utf-8"))
        data["files"]["../escape"] = {"sha256": "", "size": 0}
        (valid / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(ConfigError):
            verify_archive(valid)
        with self.assertRaises(ConfigError):
            verify_archive(Path(self.tmp.name) / "missing")

    def test_path_validation_and_symlink_ancestor(self) -> None:
        self.assertFalse(_relative_file("../outside"))
        self.assertFalse(_relative_file("C:\\outside"))
        self.assertFalse(_relative_file(None))
        self.assertFalse(_relative_file(""))
        with self.assertRaises(ValueError):
            _beneath(self.archive, "../outside")
        create_archive(self.workspace.state, self.archive)
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        (outside / "file").write_text("x", encoding="utf-8")
        moved = self.archive / "linked"
        self.symlink(moved, outside, target_is_directory=True)
        with self.assertRaises(ConfigError):
            verify_archive(self.archive)

    def test_internal_symlink_is_rejected(self) -> None:
        create_archive(self.workspace.state, self.archive)
        item = self.archive / "inside.txt"
        item.write_text("inside", encoding="utf-8")
        self.symlink(self.archive / "linked.txt", item)
        with self.assertRaises(ValueError):
            _beneath(self.archive, "linked.txt")

    def test_invalid_archive_sources_are_skipped(self) -> None:
        state = self.workspace.state
        invalid_log = state.root / "logs" / "invalid name.log"
        invalid_log.parent.mkdir(exist_ok=True)
        invalid_log.write_text("skip", encoding="utf-8")
        invalid_remote = state.root / "remote-runs" / "bad!"
        invalid_remote.mkdir(parents=True)
        (invalid_remote / "report.txt").write_text("skip", encoding="utf-8")
        store = RequestStore(state)
        bad_name = store.records / "req-bad!"
        bad_name.mkdir(parents=True)
        mismatch = store.records / "req-mismatch"
        mismatch.mkdir()
        (mismatch / "request.json").write_text('{"id":"other"}', encoding="utf-8")
        missing_input = store.records / "req-no-input"
        missing_input.mkdir()
        (missing_input / "request.json").write_text('{"id":"req-no-input"}', encoding="utf-8")
        (missing_input / "runs.json").write_text("[]", encoding="utf-8")
        create_archive(state, self.archive, include_requests=True)
        names = verify_archive(self.archive)["files"]
        self.assertNotIn("requests/req-mismatch/request.json", names)

    def test_create_archive_rejects_symlink_parent(self) -> None:
        actual = Path(self.tmp.name) / "actual-parent"
        actual.mkdir()
        link = Path(self.tmp.name) / "parent-link"
        self.symlink(link, actual, target_is_directory=True)
        with self.assertRaises(ConfigError):
            create_archive(self.workspace.state, link / "archive")
        self.assertIsNone(_identity(Path(self.tmp.name) / "missing-identity"))

    def test_verify_rejects_wrong_inventory_and_entry_shapes(self) -> None:
        create_archive(self.workspace.state, self.archive)
        manifest_path = self.archive / "manifest.json"
        original = json.loads(manifest_path.read_text(encoding="utf-8"))
        variants = []
        duplicate = json.loads(json.dumps(original))
        duplicate["files"]["manifest.json"] = {"sha256": "", "size": 0}
        variants.append(duplicate)
        invalid_entry = json.loads(json.dumps(original))
        invalid_entry["files"]["data/runs.csv"] = []
        variants.append(invalid_entry)
        bad_hash = json.loads(json.dumps(original))
        bad_hash["files"]["data/runs.csv"]["sha256"] = "bad"
        variants.append(bad_hash)
        for manifest in variants:
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaises(ConfigError):
                verify_archive(self.archive)

    def test_verify_rejects_symlink_manifest(self) -> None:
        create_archive(self.workspace.state, self.archive)
        manifest = self.archive / "manifest.json"
        manifest.unlink()
        self.symlink(manifest, self.archive / "missing-manifest.json")
        with self.assertRaises(ConfigError):
            verify_archive(self.archive)

    def test_beneath_rejects_escaping_and_link_paths(self) -> None:
        create_archive(self.workspace.state, self.archive)
        outside = Path(self.tmp.name) / "secret"
        outside.write_text("secret", encoding="utf-8")
        self.symlink(self.archive / "escape", outside)
        with self.assertRaises(ValueError):
            _beneath(self.archive, "escape")

    def test_unlocked_rejects_unavailable_age_and_malformed_tar(self) -> None:
        with patch("fluffle.archive.subprocess.run", side_effect=FileNotFoundError):
            with self.assertRaises(ConfigError):
                with _unlocked(self.archive, Path("identity")):
                    pass
        with patch(
            "fluffle.archive.subprocess.run",
            side_effect=lambda command, **kwargs: Path(command[command.index("-o") + 1]).write_bytes(b"not tar"),
        ):
            with self.assertRaises(ConfigError):
                with _unlocked(self.archive, Path("identity")):
                    pass

    def test_replay_requires_opt_in_pack(self) -> None:
        repo = self.workspace.root / "projects/app"
        gitconfig = Path(self.tmp.name) / "global-gitconfig"
        gitconfig.write_text("", encoding="utf-8")
        env = {**os.environ, "GIT_CONFIG_GLOBAL": str(gitconfig)}

        def git(*args: str) -> str:
            return subprocess.run(
                ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env
            ).stdout.strip()

        git("init", "-q", "-b", "main")
        git("config", "user.email", "user@example.com")
        git("config", "user.name", "alice-example")
        (repo / "tracked.txt").write_text("base input\n", encoding="utf-8")
        git("add", ".")
        git("commit", "-qm", "base")
        (repo / "tracked.txt").write_text("local patch input\n", encoding="utf-8")
        store = RequestStore(self.workspace.state)
        request = store.create(repo, "example/repo", base="HEAD", profiles=["team-a"], local=True)
        create_archive(self.workspace.state, self.archive)
        with self.assertRaises(ConfigError):
            with replay_request(self.archive, request["id"]):
                pass
        self.archive = Path(self.tmp.name) / "with-requests"
        create_archive(self.workspace.state, self.archive, include_requests=True)
        included = verify_archive(self.archive)["files"]
        self.assertIn(f"requests/{request['id']}/objects.pack", included)
        self.assertIn(f"requests/{request['id']}/changes.patch", included)
        with replay_request(self.archive, request["id"]) as checkout:
            self.assertEqual((checkout / "tracked.txt").read_text(encoding="utf-8"), "local patch input\n")

    def test_rejects_symlinked_snapshot_file(self) -> None:
        create_archive(self.workspace.state, self.archive)
        target = self.archive / "logs/run-1.log"
        target.unlink()
        self.symlink(target, self.archive / "manifest.json")
        with self.assertRaises(ConfigError):
            verify_archive(self.archive)

    def test_copy_checkout_rejects_symlink_and_existing_destination(self) -> None:
        source = Path(self.tmp.name) / "checkout"
        source.mkdir()
        (source / "nested").mkdir()
        (source / "nested" / "inside.txt").write_text("nested", encoding="utf-8")
        (source / "file.txt").write_text("ok", encoding="utf-8")
        (source / "file.txt").chmod(0o700)
        target = Path(self.tmp.name) / "copy"
        self.assertEqual(copy_checkout(source, target), target)
        if os.name == "posix":
            self.assertTrue((target / "file.txt").stat().st_mode & stat.S_IXUSR)
        with self.assertRaises(ConfigError):
            copy_checkout(source, target)
        self.symlink(source / "link", source / "file.txt")
        other = Path(self.tmp.name) / "other"
        copy_checkout(source, other)
        self.assertTrue((other / "link").is_symlink())

    def test_copy_checkout_preserves_directory_symlink_created_before_target(self) -> None:
        source = self.archive
        source.mkdir()
        directory = source / "zdir"
        directory.mkdir()
        item = directory / "report"
        item.write_text("example", encoding="utf-8")
        link = source / "alink"
        self.symlink(link, Path("zdir"), target_is_directory=True)
        destination = source.with_name("copied")
        with patch.object(Path, "rglob", return_value=iter((link, directory, item))):
            copy_checkout(source, destination)
        self.assertTrue((destination / "alink").is_dir())
        self.assertEqual((destination / "alink" / "report").read_text(encoding="utf-8"), "example")

    def test_copy_checkout_rejects_non_regular_entry(self) -> None:
        source = Path(self.tmp.name) / "fifo-source"
        source.mkdir()
        pipe = source / "pipe"
        pipe.write_text("synthetic", encoding="utf-8")
        path_type = type(pipe)
        original_is_file = path_type.is_file

        def report_non_regular(item):
            return False if item == pipe else original_is_file(item)

        with patch.object(path_type, "is_file", report_non_regular):
            with self.assertRaises(ConfigError):
                copy_checkout(source, Path(self.tmp.name) / "fifo-copy")

    def test_invalid_request_and_missing_request(self) -> None:
        create_archive(self.workspace.state, self.archive)
        with self.assertRaises(ConfigError):
            with replay_request(self.archive, "../bad"):
                pass
        with self.assertRaises(ConfigError):
            with replay_request(self.archive, "req-missing"):
                pass

    def test_empty_state_and_skips_invalid_sources(self) -> None:
        empty_state = type(self.workspace.state)(Path(self.tmp.name) / "empty-state")
        empty_archive = Path(self.tmp.name) / "empty-archive"
        create_archive(empty_state, empty_archive, include_requests=True)
        self.assertEqual(verify_archive(empty_archive)["files"], {})
        state = self.workspace.state
        (state.root / "remote-runs" / "bad/id").mkdir(parents=True)
        (state.root / "remote-runs" / "bad" / "report.txt").write_text("skip", encoding="utf-8")
        store = RequestStore(state)
        invalid = store.records / "req-invalid"
        invalid.mkdir(parents=True)
        (invalid / "request.json").write_text("not-json", encoding="utf-8")
        wrong_runs = store.records / "req-wrong"
        wrong_runs.mkdir()
        (wrong_runs / "request.json").write_text('{"id":"req-wrong"}', encoding="utf-8")
        (wrong_runs / "runs.json").write_text("{}", encoding="utf-8")
        (state.runs_csv).write_text(
            "request_id,profile,output_path\n1,bad profile,report.txt\n2,team-a,../bad.txt\n",
            encoding="utf-8",
        )
        create_archive(state, self.archive, include_requests=True)
        names = verify_archive(self.archive)["files"]
        self.assertNotIn("requests/req-invalid/request.json", names)
        self.assertNotIn("requests/req-wrong/request.json", names)

    def test_run_index_read_error_is_actionable(self) -> None:
        self.workspace.state.runs_csv.write_bytes(b"\xff")
        with self.assertRaises(ConfigError):
            create_archive(self.workspace.state, self.archive)

    def test_age_tar_rejects_non_file_members(self) -> None:
        import io
        import tarfile

        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            member = tarfile.TarInfo("folder")
            member.type = tarfile.DIRTYPE
            tar.addfile(member)
        tar_bytes = buffer.getvalue()

        def decrypt(command, **kwargs):
            Path(command[command.index("-o") + 1]).write_bytes(tar_bytes)

        with patch("fluffle.archive.subprocess.run", side_effect=decrypt):
            with self.assertRaises(ConfigError):
                with _unlocked(self.archive, Path("identity")):
                    pass

    def test_age_export_subprocess_failure_is_reported(self) -> None:
        import subprocess as subprocess_module

        with patch("fluffle.archive.subprocess.run", side_effect=subprocess_module.CalledProcessError(1, "age")):
            with self.assertRaises(ConfigError):
                create_encrypted_archive(self.workspace.state, self.archive, Path(self.tmp.name) / "recipients")

    def test_age_export_unavailable_and_existing_target(self) -> None:
        with self.assertRaises(ConfigError):
            create_encrypted_archive(self.workspace.state, self.archive, Path("recipients"))
        existing = Path(self.tmp.name) / "existing.age"
        existing.write_text("old", encoding="utf-8")
        with self.assertRaises(ConfigError):
            create_encrypted_archive(self.workspace.state, existing, Path("recipients"))

    def test_age_export_rejects_symlink_parent(self) -> None:
        parent = Path(self.tmp.name) / "target"
        parent.mkdir()
        link = Path(self.tmp.name) / "target-link"
        self.symlink(link, parent, target_is_directory=True)

        def fake_age(command, **kwargs):
            Path(command[command.index("-o") + 1]).write_bytes(b"ciphertext")

        with patch("fluffle.archive.subprocess.run", side_effect=fake_age):
            with self.assertRaises(ConfigError):
                create_encrypted_archive(self.workspace.state, link / "archive.age", Path("recipients"))

    def test_age_export_removes_only_its_own_partial_output(self) -> None:
        destination = Path(self.tmp.name) / "partial.age"
        real_restrict = __import__("fluffle.archive", fromlist=["restrict"]).restrict

        def fake_age(command, **kwargs):
            Path(command[command.index("-o") + 1]).write_bytes(b"ciphertext")

        def fail_final_restrict(path, mode):
            if Path(path) == destination:
                raise OSError("synthetic permission error")
            real_restrict(path, mode)

        with (
            patch("fluffle.archive.subprocess.run", side_effect=fake_age),
            patch("fluffle.archive.restrict", side_effect=fail_final_restrict),
        ):
            with self.assertRaises(ConfigError):
                create_encrypted_archive(self.workspace.state, destination, Path("recipients"))
        self.assertFalse(destination.exists())

    def test_checkout_source_must_be_directory(self) -> None:
        with self.assertRaises(ConfigError):
            copy_checkout(Path(self.tmp.name) / "not-a-directory", Path(self.tmp.name) / "copy")
        target = Path(self.tmp.name) / "real-source"
        target.mkdir()
        link = Path(self.tmp.name) / "source-link"
        self.symlink(link, target, target_is_directory=True)
        with self.assertRaises(ConfigError):
            copy_checkout(link, Path(self.tmp.name) / "copy-link")

    def test_checkout_destination_parent_symlink(self) -> None:
        source = Path(self.tmp.name) / "source"
        source.mkdir()
        parent = Path(self.tmp.name) / "dest-parent"
        parent.mkdir()
        link = Path(self.tmp.name) / "dest-link"
        self.symlink(link, parent, target_is_directory=True)
        with self.assertRaises(ConfigError):
            copy_checkout(source, link / "checkout")

    def test_age_executable_missing_on_export(self) -> None:
        with patch("fluffle.archive.subprocess.run", side_effect=FileNotFoundError):
            with self.assertRaises(ConfigError):
                create_encrypted_archive(self.workspace.state, self.archive, Path(self.tmp.name) / "recipients")

    def test_archive_replay_rejects_unexpected_request_file(self) -> None:
        request = self._make_request()
        create_archive(self.workspace.state, self.archive, include_requests=True)
        manifest_path = self.archive / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        extra = f"requests/{request['id']}/not-allowed.txt"
        data = b"unused"
        target = self.archive / extra
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        import hashlib

        manifest["files"][extra] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(ConfigError):
            with replay_request(self.archive, request["id"]):
                pass

    def test_age_export_verify_and_replay_paths(self) -> None:
        def fake_age(command, **kwargs):
            output = Path(command[command.index("-o") + 1])
            if "-R" in command:
                output.write_bytes(b"ciphertext")
            else:
                # A valid archive from the fixture is enough to exercise decryption plumbing.
                output.write_bytes(self.tar_bytes)

        encrypted = Path(self.tmp.name) / "archive.age"
        import io
        import subprocess as subprocess_module
        import tarfile

        request = self._make_request()
        with tempfile.TemporaryDirectory(dir=Path(tempfile.gettempdir()).resolve()) as folder:
            snapshot = create_archive(self.workspace.state, Path(folder) / "snapshot", include_requests=True)
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode="w") as tar:
                for item in snapshot.rglob("*"):
                    if item.is_file():
                        tar.add(item, arcname=item.relative_to(snapshot).as_posix())
            self.tar_bytes = buffer.getvalue()
        original_run = subprocess_module.run

        def fake_run(command, **kwargs):
            if command[0] == "age":
                return fake_age(command, **kwargs)
            return original_run(command, **kwargs)

        with patch("fluffle.archive.subprocess.run", side_effect=fake_run):
            create_encrypted_archive(self.workspace.state, encrypted, Path(self.tmp.name) / "recipients")
            self.assertEqual(verify_encrypted_archive(encrypted, Path(self.tmp.name) / "identity")["version"], 1)
            self.assertEqual(
                read_encrypted_artifact(encrypted, Path(self.tmp.name) / "identity", "run-1", "report"), "report"
            )
            with replay_encrypted_request(encrypted, Path(self.tmp.name) / "identity", request["id"]) as checkout:
                self.assertEqual((checkout / "tracked.txt").read_text(encoding="utf-8"), "saved review input\n")


if __name__ == "__main__":
    unittest.main()

"""Onboarding: GitHub remote parsing, owner matching, the profiles.conf write, and the 'fluffle add' flow."""

from __future__ import annotations

import contextlib
import errno
import io
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fluffle import onboard
from fluffle.cli import main
from fluffle.config import ConfigError, parse_config

IDENTITY = onboard.GhIdentity(login="Alice", orgs=frozenset({"acme-labs"}))


# Hosts are placeholders on purpose. The resolver stands in for ~/.ssh/config, so the tests
# do not depend on the machine and contain no real addresses.
PLACEHOLDER_HOSTS = {
    "gh-alias.example": "github.com",  # an SSH alias that points at GitHub
    "github.com": "github.com",
    "gitlab-alias.example": "gitlab.com",  # an alias that points elsewhere
    "other.example": "other.example",
}


def resolve_placeholder(host: str) -> str:
    return PLACEHOLDER_HOSTS.get(host, host)


def rename_no_replace_for_test(source: Path, destination: Path) -> None:
    """Deterministic fallback primitive for tests that need to exercise the caller."""
    with destination.open("xb") as handle:
        handle.write(source.read_bytes())
    source.unlink()


class RemoteParsingTests(unittest.TestCase):
    def test_common_remote_forms_for_a_github_host(self) -> None:
        cases = {
            "git@gh-alias.example:owner/app.git": ("owner", "app"),
            "git@gh-alias.example:owner/app": ("owner", "app"),
            "ssh://git@gh-alias.example/owner/app.git": ("owner", "app"),
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(onboard.parse_github_remote(url, resolve_host=resolve_placeholder), expected)

    def test_https_remotes_use_the_literal_host_not_an_ssh_alias(self) -> None:
        # gh-alias.example resolves to github.com only through ~/.ssh/config. An https:// origin does not use
        # that alias, so it is not a GitHub remote for profile selection.
        for url in ["https://gh-alias.example/owner/app.git", "https://token@gh-alias.example/owner/app/"]:
            with self.subTest(url=url):
                self.assertIsNone(onboard.parse_github_remote(url, resolve_host=resolve_placeholder))

    def test_https_github_remotes_are_matched(self) -> None:
        self.assertEqual(
            onboard.parse_github_remote("https://github.com/owner/app.git", resolve_host=resolve_placeholder),
            ("owner", "app"),
        )

    def test_non_github_remotes_are_not_matched(self) -> None:
        for url in [
            "git@gitlab-alias.example:owner/app.git",
            "https://other.example/owner/app",
            "/local/path",
        ]:
            with self.subTest(url=url):
                self.assertIsNone(onboard.parse_github_remote(url, resolve_host=resolve_placeholder))

    def test_an_ssh_alias_for_github_is_matched(self) -> None:
        # Many people keep a second GitHub account behind an alias such as github-work in ~/.ssh/config.
        self.assertEqual(
            onboard.parse_github_remote("git@gh-alias.example:team/app.git", resolve_host=resolve_placeholder),
            ("team", "app"),
        )


class OwnerMatchTests(unittest.TestCase):
    def test_own_account_matches_case_insensitively(self) -> None:
        self.assertEqual(onboard.owner_relation("alice", IDENTITY), "your GitHub account")

    def test_an_organization_the_account_belongs_to_matches(self) -> None:
        self.assertEqual(onboard.owner_relation("ACME-labs", IDENTITY), "an organization you belong to")

    def test_an_unrelated_owner_does_not_match(self) -> None:
        self.assertIsNone(onboard.owner_relation("someone-else", IDENTITY))

    def test_another_account_signed_in_to_gh_matches(self) -> None:
        identity = onboard.GhIdentity(login="work", accounts=frozenset({"work", "personal"}))
        self.assertIsNone(onboard.owner_relation("personal", onboard.GhIdentity(login="work")))
        self.assertEqual(
            onboard.owner_relation("personal", identity), "another GitHub account you are signed in to with gh"
        )

    def test_denied_organization_lookup_keeps_the_verified_login(self) -> None:
        def fake_gh(args: list[str], merge_stderr: bool = False) -> str:
            if "user/orgs" in args:
                raise onboard.GhError("gh is not signed in. Run 'gh auth login' to link your GitHub account.")
            if args[-1] == ".login":
                return "alice-example\n"
            return "github.com\n  ✓ Logged in to github.com account alice-example (keyring)\n"

        with mock.patch.object(onboard, "_gh", side_effect=fake_gh):
            found = onboard.gh_identity()
        self.assertEqual(found.login, "alice-example")
        self.assertEqual(found.orgs, frozenset())

    def test_gh_account_lines_are_read(self) -> None:
        status = (
            "github.com\n  ✓ Logged in to github.com account alice-example (keyring)\n"
            "  ✓ Logged in to github.com account bob-example (keyring)\n"
        )
        with mock.patch.object(onboard, "_gh", side_effect=["alice-example", "", status]) as gh:
            found = onboard.gh_identity()
        self.assertEqual(found.login, "alice-example")
        self.assertEqual(found.accounts, frozenset({"alice-example", "bob-example"}))
        self.assertEqual(
            gh.call_args_list,
            [
                mock.call(["api", "--hostname", "github.com", "user", "--jq", ".login"]),
                mock.call(["api", "--hostname", "github.com", "user/orgs", "--paginate", "--jq", ".[].login"]),
                mock.call(["auth", "status", "--hostname", "github.com"], merge_stderr=True),
            ],
        )


class ConfigWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "code"
        (self.root / "app" / ".git").mkdir(parents=True)
        (self.root / "other" / ".git").mkdir(parents=True)
        self.conf = self.base / "profiles.conf"
        self.conf.write_text(f"root {self.root}\nprofile team 2\n", encoding="utf-8", newline="\n")

    def test_atomic_write_applies_private_mode_on_posix(self) -> None:
        target = self.base / "posix-mode.conf"
        fake_os = SimpleNamespace(**{**vars(os), "name": "posix", "chmod": mock.Mock()})
        with mock.patch.object(onboard, "os", fake_os):
            onboard._write_atomic(target, "private settings\n")
        fake_os.chmod.assert_called_once_with(mock.ANY, 0o600)

    def test_closed_stderr_does_not_mask_atomic_write_failure(self) -> None:
        stderr = io.StringIO()
        stderr.close()
        with (
            contextlib.redirect_stderr(stderr),
            mock.patch.object(onboard.os, "replace", side_effect=OSError("publication failed")),
            mock.patch.object(Path, "unlink", side_effect=OSError("cleanup failed")),
            self.assertRaisesRegex(OSError, "publication failed"),
        ):
            onboard._write_atomic(self.conf, "new settings\n")

    def test_atomic_write_skips_posix_mode_on_windows(self) -> None:
        target = self.base / "windows-mode.conf"
        fake_os = SimpleNamespace(**{**vars(os), "name": "nt", "chmod": mock.Mock()})
        with mock.patch.object(onboard, "os", fake_os):
            onboard._write_atomic(target, "settings\n")
        fake_os.chmod.assert_not_called()

    def test_non_utf8_settings_are_a_config_error_not_a_traceback(self) -> None:
        self.conf.write_bytes(f"root {self.root}\n".encode() + b"profile \xff 2\n")
        with self.assertRaisesRegex(ConfigError, "profiles.conf is not valid UTF-8"):
            onboard.add_profile(self.conf, "new", 3)
        with self.assertRaisesRegex(ConfigError, "profiles.conf is not valid UTF-8"):
            onboard.add_mapping(self.conf, "team", 2, "app")

    def test_profile_publish_hook_refuses_a_setting_changed_during_the_write(self) -> None:
        original = self.conf.read_text(encoding="utf-8") + "context ctx-a\n"
        self.conf.write_text(original, encoding="utf-8", newline="\n")
        changed = original.replace("context ctx-a", "context ctx-b")
        seen: list[str | None] = []

        def validate(current) -> None:
            seen.append(current.docker_context)
            if len(seen) == 1:
                # The first hook runs before the backup is staged. Editing the file here makes the
                # write refuse before publication, whichever check sees the edit first.
                self.conf.write_text(changed, encoding="utf-8", newline="\n")
            if current.docker_context != "ctx-a":
                raise ConfigError("the Docker context changed in profiles.conf")

        with self.assertRaises(ConfigError):
            onboard.add_profile(self.conf, "fresh", 3, validate_config=validate)
        self.assertEqual(self.conf.read_text(encoding="utf-8"), changed)
        self.assertNotIn("profile fresh", self.conf.read_text(encoding="utf-8"))

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_validate_config_source_rejects_a_symlink_loop(self) -> None:
        source = self.base / "source-loop.conf"
        source.symlink_to(source.name)
        with self.assertRaisesRegex(ConfigError, "settings file changed while saving"):
            onboard._validate_config_source(self.conf, source)

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_parse_config_converts_settings_symlink_loop_to_config_error_with_text(self) -> None:
        source = self.base / "settings-loop.conf"
        source.symlink_to(source.name)
        with self.assertRaisesRegex(ConfigError, "cannot resolve settings path"):
            parse_config(source, text=f"root {self.root}\nprofile team 2\n")

    def test_config_write_validation_failure_does_not_roll_back_an_unrelated_backup(self) -> None:
        backup = self.conf.with_name(self.conf.name + ".bak")
        backup.unlink(missing_ok=True)
        original = self.conf.read_text(encoding="utf-8")

        def create_unrelated_backup_then_fail() -> None:
            backup.write_text("operator backup\n", encoding="utf-8", newline="\n")
            raise ConfigError("settings target changed")

        with self.assertRaisesRegex(ConfigError, "settings target changed"):
            onboard._write_config(
                self.conf,
                original,
                original + "profile other 2\n",
                before_publish=create_unrelated_backup_then_fail,
            )
        self.assertEqual(backup.read_text(encoding="utf-8"), "operator backup\n")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), original)

    def require_hard_links(self) -> None:
        source = self.base / ".hard-link-probe-source"
        destination = self.base / ".hard-link-probe-destination"
        source.write_text("probe", encoding="utf-8", newline="\n")
        try:
            os.link(source, destination)
        except OSError as exc:
            self.skipTest(f"hard links are unavailable on this filesystem: {exc}")
        finally:
            source.unlink(missing_ok=True)
            destination.unlink(missing_ok=True)

    def test_atomic_create_reports_cleanup_failure_after_publication_as_warning(self) -> None:
        self.require_hard_links()
        fresh = self.base / "published-first-run.conf"
        real_unlink = Path.unlink
        staged = []

        def fail_temporary_cleanup(path: Path, *args, **kwargs) -> None:
            if path.parent == fresh.parent and path.name.startswith(f".{fresh.name}."):
                staged.append(path)
                raise OSError("temporary cleanup failed")
            real_unlink(path, *args, **kwargs)

        with (
            mock.patch.object(Path, "unlink", fail_temporary_cleanup),
            mock.patch("builtins.print") as warning,
        ):
            onboard._write_atomic(fresh, f"root {self.root}\n", require_absent=True)
        self.assertEqual(fresh.read_text(encoding="utf-8"), f"root {self.root}\n")
        warning.assert_called_once()
        self.assertIn("settings were published", warning.call_args.args[0])
        self.assertEqual(len(staged), 1)
        real_unlink(staged[0])

    def test_atomic_create_keeps_write_result_when_warning_cannot_be_printed(self) -> None:
        self.require_hard_links()
        fresh = self.base / "quiet-published-first-run.conf"
        real_unlink = Path.unlink
        staged = []

        def fail_temporary_cleanup(path: Path, *args, **kwargs) -> None:
            if path.parent == fresh.parent and path.name.startswith(f".{fresh.name}."):
                staged.append(path)
                raise OSError("temporary cleanup failed")
            real_unlink(path, *args, **kwargs)

        with (
            mock.patch.object(Path, "unlink", fail_temporary_cleanup),
            mock.patch("builtins.print", side_effect=OSError("stderr unavailable")),
        ):
            onboard._write_atomic(fresh, f"root {self.root}\n", require_absent=True)
        self.assertEqual(fresh.read_text(encoding="utf-8"), f"root {self.root}\n")
        self.assertEqual(len(staged), 1)
        real_unlink(staged[0])

    def test_atomic_create_keeps_original_error_when_cleanup_fails(self) -> None:
        fresh = self.base / "unpublished-first-run.conf"
        real_unlink = Path.unlink
        staged = []

        def fail_temporary_cleanup(path: Path, *args, **kwargs) -> None:
            if path.parent == fresh.parent and path.name.startswith(f".{fresh.name}."):
                staged.append(path)
                raise OSError("temporary cleanup failed before publication")
            real_unlink(path, *args, **kwargs)

        with (
            mock.patch.object(onboard.os, "link", side_effect=OSError("link failed")),
            mock.patch.object(onboard, "_rename_no_replace", side_effect=OSError("rename failed")),
            mock.patch.object(Path, "unlink", fail_temporary_cleanup),
            mock.patch("builtins.print") as warning,
            self.assertRaisesRegex(OSError, "rename failed"),
        ):
            onboard._write_atomic(fresh, f"root {self.root}\n", require_absent=True)
        self.assertFalse(fresh.exists())
        warning.assert_called_once()
        self.assertIn("temporary cleanup failed before publication", warning.call_args.args[0])
        self.assertEqual(len(staged), 1)
        real_unlink(staged[0])

    def test_atomic_cleanup_failure_does_not_mask_config_validation_error(self) -> None:
        fresh = self.base / "changed-before-write.conf"
        fresh.write_text("competing settings\n", encoding="utf-8", newline="\n")
        real_unlink = Path.unlink
        staged = []

        def fail_temporary_cleanup(path: Path, *args, **kwargs) -> None:
            if path.parent == fresh.parent and path.name.startswith(f".{fresh.name}."):
                staged.append(path)
                raise OSError("temporary cleanup failed")
            real_unlink(path, *args, **kwargs)

        with (
            mock.patch.object(Path, "unlink", fail_temporary_cleanup),
            mock.patch("builtins.print"),
            self.assertRaisesRegex(ConfigError, "configuration changed"),
        ):
            onboard._write_atomic(fresh, "new settings\n", expected_current="stale settings\n")
        self.assertEqual(fresh.read_text(encoding="utf-8"), "competing settings\n")
        self.assertEqual(len(staged), 1)
        real_unlink(staged[0])

    def test_new_profile_and_repo_are_appended_and_backed_up(self) -> None:
        self.assertTrue(onboard.add_mapping(self.conf, "newprof", 4, "app"))
        config = parse_config(self.conf)
        self.assertEqual(config.profiles["newprof"].limit, 4)
        self.assertEqual(config.repos["app"].profile, "newprof")
        self.assertTrue(self.conf.with_name("profiles.conf.bak").is_file())

    def test_resolve_repo_preserves_redundant_relative_tilde_prefix(self) -> None:
        repo = self.root / "~" / "app"
        (repo / ".git").mkdir(parents=True)
        self.assertEqual(onboard.resolve_repo(self.root.resolve(), ".//~/app"), repo.resolve())

    def test_repository_path_preserves_relative_tilde_component_and_posix_backslash(self) -> None:
        self.assertEqual(onboard.repository_path("./~team/app"), Path("~team/app"))
        self.assertEqual(onboard.repository_path("./~/app"), Path("~/app"))
        if os.name != "nt":
            self.assertEqual(onboard.repository_path("./team\\app"), Path("team\\app"))
        self.assertEqual(onboard.repository_path("~/app"), Path.home() / "app")

    def test_ensure_config_root_accepts_same_root_and_rejects_a_conflict_under_lock(self) -> None:
        active = False

        @contextlib.contextmanager
        def tracked_lock(path: Path):
            nonlocal active
            self.assertEqual(path, self.conf.with_name(self.conf.name + ".lock"))
            active = True
            try:
                yield
            finally:
                active = False

        real_parse = onboard.parse_config

        def checked_parse(path: Path, *, text: str | None = None):
            self.assertTrue(active, "config parse must happen while the lock context is active")
            return real_parse(path, text=text)

        with (
            mock.patch.object(onboard, "file_lock", side_effect=tracked_lock),
            mock.patch.object(onboard, "parse_config", side_effect=checked_parse),
        ):
            self.assertEqual(onboard.ensure_config_root(self.conf, self.root).root.resolve(), self.root.resolve())
            with self.assertRaises(ConfigError) as raised:
                onboard.ensure_config_root(self.conf, self.base)
        self.assertIn(str(self.root.resolve()), str(raised.exception))

    def test_ensure_config_root_creates_first_run_config(self) -> None:
        missing = self.base / "first-run.conf"
        config = onboard.ensure_config_root(missing, self.root)
        self.assertEqual(config.root.resolve(), self.root.resolve())
        self.assertTrue(missing.exists())

    def test_ensure_config_root_falls_back_when_hard_links_are_unsupported(self) -> None:
        missing = self.base / "first-run-no-links.conf"
        with (
            mock.patch.object(onboard.os, "link", side_effect=OSError("hard links unavailable")),
            mock.patch.object(onboard, "_rename_no_replace", side_effect=rename_no_replace_for_test),
        ):
            config = onboard.ensure_config_root(missing, self.root)
        self.assertEqual(config.root.resolve(), self.root.resolve())
        self.assertTrue(missing.exists())
        self.assertEqual(parse_config(missing).root.resolve(), self.root.resolve())

    def test_first_run_fallback_does_not_overwrite_a_racing_config(self) -> None:
        missing = self.base / "first-run-race.conf"

        def create_before_fallback(_source, destination):
            Path(destination).write_text("root /different\n", encoding="utf-8", newline="\n")
            raise OSError("hard links unavailable")

        with (
            mock.patch.object(onboard.os, "link", side_effect=create_before_fallback),
            mock.patch.object(onboard, "_rename_no_replace", side_effect=rename_no_replace_for_test),
            self.assertRaisesRegex(ConfigError, "was created while saving"),
        ):
            onboard.ensure_config_root(missing, self.root)
        self.assertEqual(missing.read_text(encoding="utf-8"), "root /different\n")

    def test_rename_no_replace_refuses_an_existing_destination(self) -> None:
        source = self.base / "staged.conf"
        destination = self.base / "existing.conf"
        source.write_text("root /staged\n", encoding="utf-8", newline="\n")
        destination.write_text("root /existing\n", encoding="utf-8", newline="\n")
        try:
            onboard._rename_no_replace(source, destination)
        except FileExistsError:
            pass
        except OSError as exc:
            unsupported = {getattr(errno, name, None) for name in ("ENOSYS", "EINVAL", "EOPNOTSUPP", "ENOTSUP")}
            if exc.errno in unsupported or (
                exc.errno is None and "does not support atomic no-replace publication" in str(exc)
            ):
                self.skipTest("test filesystem does not support atomic no-replace rename")
            raise
        else:
            self.fail("no-replace rename unexpectedly replaced an existing destination")
        self.assertEqual(destination.read_text(encoding="utf-8"), "root /existing\n")
        self.assertEqual(source.read_text(encoding="utf-8"), "root /staged\n")

    @unittest.skipIf(os.name == "nt", "macOS uses the Darwin rename helper")
    def test_rename_no_replace_uses_macos_renamex_np(self) -> None:
        import ctypes

        source = self.base / "mac-staged.conf"
        destination = self.base / "mac-config.conf"
        rename_exclusive = mock.Mock(return_value=0)
        libc = mock.Mock(renamex_np=rename_exclusive)
        with (
            mock.patch.object(onboard.sys, "platform", "darwin"),
            mock.patch.object(ctypes, "CDLL", return_value=libc),
        ):
            onboard._rename_no_replace(source, destination)
        rename_exclusive.assert_called_once()

    @unittest.skipIf(os.name == "nt", "Windows uses its native no-replace rename path")
    def test_rename_no_replace_uses_linux_renameat2(self) -> None:
        import ctypes

        source = self.base / "linux-staged.conf"
        destination = self.base / "linux-config.conf"
        renameat2 = mock.Mock(return_value=0)
        libc = mock.Mock(renameat2=renameat2)
        with (
            mock.patch.object(onboard.sys, "platform", "linux"),
            mock.patch.object(ctypes, "CDLL", return_value=libc),
        ):
            onboard._rename_no_replace(source, destination)
        renameat2.assert_called_once_with(-100, os.fsencode(source), -100, os.fsencode(destination), 1)

    @unittest.skipIf(os.name == "nt", "Windows provides no-replace semantics through os.rename")
    def test_first_run_fails_without_publishing_when_no_no_replace_primitive_exists(self) -> None:
        import ctypes

        missing = self.base / "first-run-no-primitive.conf"
        with (
            mock.patch.object(onboard.os, "link", side_effect=OSError("hard links unavailable")),
            mock.patch.object(onboard.sys, "platform", "unsupported"),
            mock.patch.object(ctypes, "CDLL", return_value=object()),
            self.assertRaisesRegex(OSError, "no-replace publication"),
        ):
            onboard.ensure_config_root(missing, self.root)
        self.assertFalse(missing.exists())

    def test_ensure_config_root_refuses_a_missing_or_relative_root(self) -> None:
        fresh = self.base / "bad-root.conf"
        with self.assertRaisesRegex(ConfigError, "absolute path"):
            onboard.ensure_config_root(fresh, Path("relative"))
        with self.assertRaisesRegex(ConfigError, "absolute path"):
            onboard.ensure_config_root(fresh, self.base / "missing")
        self.assertFalse(fresh.exists())

    def test_add_mapping_holds_the_config_lock(self) -> None:
        active_id = None
        next_id = 0
        read_ids = []
        write_id = None

        @contextlib.contextmanager
        def tracked_lock(path: Path):
            nonlocal active_id, next_id
            self.assertEqual(path, self.conf.with_name(self.conf.name + ".lock"))
            next_id += 1
            active_id = next_id
            try:
                yield
            finally:
                active_id = None

        real_read = onboard._read_config_text

        def checked_read(path: Path) -> str:
            nonlocal read_ids
            self.assertIsNotNone(active_id, "config read must happen while the lock context is active")
            read_ids.append(active_id)
            return real_read(path)

        real_write = onboard._write_config

        def checked_write(*args, **kwargs):
            nonlocal write_id
            self.assertIsNotNone(active_id, "config publication must happen while the lock context is active")
            write_id = active_id
            return real_write(*args, **kwargs)

        with (
            mock.patch.object(onboard, "file_lock", side_effect=tracked_lock),
            mock.patch.object(onboard, "_read_config_text", side_effect=checked_read),
            mock.patch.object(onboard, "_write_config", side_effect=checked_write),
        ):
            onboard.add_mapping(self.conf, "newprof", 4, "app")
        self.assertTrue(read_ids)
        self.assertIsNotNone(write_id)
        self.assertEqual(set(read_ids), {write_id}, "the config read and publication share one lock acquisition")

    def test_existing_profile_keeps_its_limit(self) -> None:
        onboard.add_mapping(self.conf, "team", 9, "app")
        self.assertEqual(parse_config(self.conf).profiles["team"].limit, 2)

    def test_same_mapping_twice_changes_nothing(self) -> None:
        onboard.add_mapping(self.conf, "team", 2, "app")
        self.assertFalse(onboard.add_mapping(self.conf, "team", 2, "app"))

    def test_repo_mapped_to_another_profile_is_not_moved(self) -> None:
        onboard.add_mapping(self.conf, "team", 2, "app")
        with self.assertRaises(ConfigError):
            onboard.add_mapping(self.conf, "other", 2, "app")

    def test_invalid_profile_name_is_refused(self) -> None:
        with self.assertRaises(ConfigError):
            onboard.add_mapping(self.conf, "bad name!", 2, "app")

    def test_profile_names_cannot_start_with_a_dash(self) -> None:
        for name in ("team-a", "1team", "a_b", "A9", "_team"):
            with self.subTest(name=name):
                self.assertIn(name, onboard.add_profile(self.conf, name, 2).profiles)
        onboard.add_mapping(self.conf, "_team", 2, "app")
        self.assertIn("profile _team 2", self.conf.read_text(encoding="utf-8"))
        for name in ("-team", "-1", "--", "-h"):
            with self.subTest(name=name), self.assertRaisesRegex(ConfigError, "profile names cannot start with '-'"):
                onboard.add_mapping(self.conf, name, 2, "app")

    def test_add_profile_is_standalone_and_backed_up(self) -> None:
        result = onboard.add_profile(self.conf, "new_profile", 5)
        self.assertEqual(result.profiles["new_profile"].limit, 5)
        self.assertEqual(result.repos, {})
        self.assertEqual(
            self.conf.with_name("profiles.conf.bak").read_text(encoding="utf-8"),
            f"root {self.root}\nprofile team 2\n",
        )

    def test_add_profile_rejects_duplicate_name_invalid_name_and_bad_limit(self) -> None:
        for name, limit in [
            ("team", 2),
            ("bad name", 2),
            ("-team", 2),
            ("-1", 2),
            ("--", 2),
            ("-h", 2),
            ("evidence", 2),
            ("EVIDENCE", 2),
            ("valid", 0),
            ("valid", -1),
            ("valid", True),
        ]:
            with self.subTest(name=name, limit=limit), self.assertRaises(ConfigError):
                onboard.add_profile(self.conf, name, limit)

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_add_profile_rejects_a_settings_source_symlink_loop(self) -> None:
        source = self.root / "profiles-alias.conf"
        source.symlink_to(source.name)
        with self.assertRaisesRegex(ConfigError, "settings file changed"):
            onboard.add_profile(self.conf, "new_profile", 5, expected_source=source)

    def test_add_profile_holds_lock_and_validates_the_rendered_text_before_writing(self) -> None:
        active_id = None
        next_id = 0
        read_ids = []
        write_id = None

        @contextlib.contextmanager
        def tracked_lock(path: Path):
            nonlocal active_id, next_id
            self.assertEqual(path, self.conf.with_name(self.conf.name + ".lock"))
            next_id += 1
            active_id = next_id
            try:
                yield
            finally:
                active_id = None

        real_read = onboard._read_config_text

        def checked_read(path: Path) -> str:
            nonlocal read_ids
            self.assertIsNotNone(active_id, "profile read must happen while the lock context is active")
            read_ids.append(active_id)
            return real_read(path)

        real_write = onboard._write_config

        def checked_write(*args, **kwargs):
            nonlocal write_id
            self.assertIsNotNone(active_id, "profile publication must happen while the lock context is active")
            write_id = active_id
            return real_write(*args, **kwargs)

        with (
            mock.patch.object(onboard, "file_lock", side_effect=tracked_lock),
            mock.patch.object(onboard, "_read_config_text", side_effect=checked_read),
            mock.patch.object(onboard, "_write_config", side_effect=checked_write),
        ):
            onboard.add_profile(self.conf, "new", 2)
        self.assertTrue(read_ids)
        self.assertIsNotNone(write_id)
        self.assertEqual(set(read_ids), {write_id}, "the profile read and publication share one lock acquisition")

        original = self.conf.read_text(encoding="utf-8")
        backup = self.conf.with_name("profiles.conf.bak").read_bytes()
        real_parse = onboard.parse_config

        def reject_rendered(path: Path, *, text: str | None = None):
            if text and "profile newer 2" in text:
                self.assertEqual(self.conf.read_text(encoding="utf-8"), original)
                self.assertEqual(self.conf.with_name("profiles.conf.bak").read_bytes(), backup)
                raise ConfigError("bad rendered config")
            return real_parse(path, text=text)

        with mock.patch.object(onboard, "parse_config", side_effect=reject_rendered):
            with self.assertRaises(ConfigError):
                onboard.add_profile(self.conf, "newer", 2)
        self.assertEqual(self.conf.read_text(encoding="utf-8"), original)
        self.assertEqual(self.conf.with_name("profiles.conf.bak").read_bytes(), backup)

    def test_add_mapping_preserves_lone_cr_when_appending(self) -> None:
        self.conf.write_bytes(f"root {self.root}\rprofile team 2\r".encode())
        self.assertTrue(onboard.add_mapping(self.conf, "team", 2, "app"))
        contents = self.conf.read_bytes()
        self.assertIn(b"repo app team\r", contents)
        self.assertNotIn(b"\n", contents)

    def test_set_mapping_edits_only_matching_repo_and_accepts_spaces(self) -> None:
        spaced = self.root / "my app"
        (spaced / ".git").mkdir(parents=True)
        original = f"# keep this\nroot {self.root}\nprofile team 2\nprofile other 3\nrepo app team\nrepo my app team\n"
        self.conf.write_text(original, encoding="utf-8", newline="\n")
        result = onboard.set_mapping(self.conf, "my app", "other", "team")
        self.assertEqual(result.repos["my app"].profile, "other")
        self.assertEqual(
            self.conf.read_text(encoding="utf-8"), original.replace("repo my app team", "repo my app other")
        )

    def test_set_mapping_adds_unmapped_record_and_is_idempotent(self) -> None:
        changed = onboard.set_mapping(self.conf, "app", "team", None)
        self.assertEqual(changed.repos["app"].profile, "team")
        before = self.conf.read_text(encoding="utf-8")
        backup = self.conf.with_name("profiles.conf.bak").read_bytes()
        onboard.set_mapping(self.conf, "app", "team", "team")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), before)
        self.assertEqual(self.conf.with_name("profiles.conf.bak").read_bytes(), backup)

    @unittest.skipIf(os.name == "nt", "POSIX symlink replacement")
    def test_set_mapping_rejects_a_checkout_symlink_changed_after_inspection(self) -> None:
        alias = self.root / "alias"
        alias.symlink_to(self.root / "app", target_is_directory=True)
        expected = str(alias.resolve())
        alias.unlink()
        alias.symlink_to(self.root / "other", target_is_directory=True)
        with self.assertRaisesRegex(ConfigError, "checkout changed"):
            onboard.set_mapping(self.conf, "alias", "team", None, expected_checkout=expected)

    @unittest.skipIf(os.name == "nt", "POSIX symlink replacement")
    def test_set_mapping_refuses_a_checkout_symlink_repointed_while_staging(self) -> None:
        current = self.root / "current"
        current.symlink_to(self.root / "app", target_is_directory=True)
        expected = str(current.resolve())
        before = self.conf.read_text(encoding="utf-8")
        real_write_atomic = onboard._write_atomic
        repointed = []

        def repoint_after_backup_is_staged(path: Path, text: str, *args, **kwargs) -> None:
            real_write_atomic(path, text, *args, **kwargs)
            if not repointed:
                repointed.append(path)
                current.unlink()
                current.symlink_to(self.root / "other", target_is_directory=True)

        with mock.patch.object(onboard, "_write_atomic", side_effect=repoint_after_backup_is_staged):
            with self.assertRaisesRegex(ConfigError, "checkout changed"):
                onboard.set_mapping(self.conf, "current", "team", None, expected_checkout=expected)
        self.assertEqual(len(repointed), 1, "the symlink must be repointed during staging")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), before)
        self.assertFalse(self.conf.with_name("profiles.conf.bak").exists())

    @unittest.skipIf(os.name == "nt", "POSIX symlink replacement")
    def test_set_mapping_refuses_a_root_symlink_repointed_while_staging(self) -> None:
        for name in ("A", "B"):
            (self.base / name / "app" / ".git").mkdir(parents=True)
        current = self.base / "current"
        current.symlink_to(self.base / "A", target_is_directory=True)
        self.conf.write_text(f"root {current}\nprofile team 2\n", encoding="utf-8", newline="\n")
        expected = str((current / "app").resolve())
        before = self.conf.read_text(encoding="utf-8")
        real_write_atomic = onboard._write_atomic
        repointed = []

        def repoint_after_backup_is_staged(path: Path, text: str, *args, **kwargs) -> None:
            real_write_atomic(path, text, *args, **kwargs)
            if not repointed:
                repointed.append(path)
                current.unlink()
                current.symlink_to(self.base / "B", target_is_directory=True)

        with mock.patch.object(onboard, "_write_atomic", side_effect=repoint_after_backup_is_staged):
            with self.assertRaisesRegex(ConfigError, "configured root changed"):
                onboard.set_mapping(self.conf, "app", "team", None, expected_checkout=expected)
        self.assertEqual(len(repointed), 1, "the root symlink must be repointed during staging")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), before)
        self.assertFalse(self.conf.with_name("profiles.conf.bak").exists())

    def test_set_mapping_rejects_a_changed_repository_key_under_a_new_root(self) -> None:
        new_root = self.root / "app"
        checkout = new_root / "nested"
        (checkout / ".git").mkdir(parents=True)
        self.conf.write_text(f"root {new_root}\nprofile team 2\n", encoding="utf-8", newline="\n")
        with self.assertRaisesRegex(ConfigError, "repository key changed"):
            onboard.set_mapping(
                self.conf,
                str(checkout),
                "team",
                None,
                expected_checkout=str(checkout.resolve()),
                expected_repository="app/nested",
            )

    def test_mapping_update_preserves_crlf_in_config_and_backup(self) -> None:
        original = f"root {self.root}\r\nprofile team 2\r\nprofile other 3\r\nrepo app team\r\n".encode()
        self.conf.write_bytes(original)
        onboard.set_mapping(self.conf, "app", "other", "team")
        self.assertEqual(self.conf.with_name("profiles.conf.bak").read_bytes(), original)
        self.assertEqual(self.conf.read_bytes(), original.replace(b"repo app team\r\n", b"repo app other\r\n"))

    @unittest.skipIf(os.name == "nt", "Windows disallows trailing spaces in names")
    def test_add_mapping_refuses_a_key_that_would_not_round_trip(self) -> None:
        (self.root / "~app " / ".git").mkdir(parents=True)
        before = self.conf.read_text(encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "cannot be represented in profiles.conf"):
            onboard.add_mapping(self.conf, "team", 2, "~app ")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), before)

    def test_add_mapping_round_trips_tilde_prefixed_and_internal_space_keys(self) -> None:
        (self.root / "~app" / ".git").mkdir(parents=True)
        (self.root / "my app" / ".git").mkdir(parents=True)
        self.assertTrue(onboard.add_mapping(self.conf, "team", 2, "~app"))
        self.assertTrue(onboard.add_mapping(self.conf, "team", 2, "my app"))
        config = parse_config(self.conf)
        self.assertEqual(config.repos["~app"].profile, "team")
        self.assertEqual(config.repos["my app"].profile, "team")

    def test_add_mapping_preserves_crlf_in_config(self) -> None:
        original = f"root {self.root}\r\nprofile team 2\r\n".encode()
        self.conf.write_bytes(original)
        self.assertTrue(onboard.add_mapping(self.conf, "team", 2, "app"))
        self.assertEqual(self.conf.read_bytes(), original + b"repo app team\r\n")

    def test_add_profile_preserves_crlf_in_config(self) -> None:
        original = f"root {self.root}\r\nprofile team 2\r\n".encode()
        self.conf.write_bytes(original)
        onboard.add_profile(self.conf, "new", 3)
        self.assertEqual(self.conf.read_bytes(), original + b"profile new 3\r\n")

    def test_config_append_ending_defaults_to_lf(self) -> None:
        self.assertEqual(onboard._append_ending(""), "\n")

    def test_mapping_update_preserves_lone_cr_and_missing_final_newline(self) -> None:
        for ending in ("\r", ""):
            with self.subTest(ending=ending):
                original = f"root {self.root}\nprofile team 2\nprofile other 3\nrepo app team{ending}".encode()
                self.conf.write_bytes(original)
                onboard.set_mapping(self.conf, "app", "other", "team")
                expected = f"root {self.root}\nprofile team 2\nprofile other 3\nrepo app other{ending}".encode()
                self.assertEqual(self.conf.read_bytes(), expected)

    def test_mapping_update_preserves_unicode_line_separator(self) -> None:
        original = f"root {self.root}\nprofile team 2\nprofile other 3\nrepo app team\u2028# next record\n"
        self.conf.write_text(original, encoding="utf-8", newline="\n")
        onboard.set_mapping(self.conf, "app", "other", "team")
        self.assertEqual(
            self.conf.read_text(encoding="utf-8"),
            original.replace("repo app team\u2028", "repo app other\u2028"),
        )

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot contain line breaks")
    def test_ensure_config_root_serializes_newlines_without_splitting_config(self) -> None:
        root = self.base / "folder\nname"
        root.mkdir()
        fresh = self.base / "newline-root.conf"
        config = onboard.ensure_config_root(fresh, root)
        self.assertEqual(config.root, root.resolve())
        self.assertEqual(parse_config(fresh).root, root.resolve())

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot contain quotes")
    def test_legacy_quote_prefixed_root_remains_literal(self) -> None:
        literal = self.base / '"work"'
        decoded = self.base / "work"
        literal.mkdir()
        decoded.mkdir()
        conf = self.base / "literal-root.conf"
        conf.write_text('root "work"\n', encoding="utf-8", newline="\n")
        self.assertEqual(parse_config(conf).root, literal.resolve())

    @unittest.skipIf(os.name == "nt", "Windows strips trailing spaces from directory names")
    def test_generated_root_json_round_trips_trailing_spaces(self) -> None:
        root = self.base / "work "
        root.mkdir()
        conf = self.base / "spaced-root.conf"
        onboard.ensure_config_root(conf, root)
        self.assertIn("root-json", conf.read_text(encoding="utf-8"))
        self.assertEqual(parse_config(conf).root, root.resolve())

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot contain quotes")
    def test_generated_root_with_leading_quote_uses_a_literal_root_record(self) -> None:
        root = self.base / '"worktrees'
        root.mkdir()
        conf = self.base / "quoted-root.conf"
        onboard.create_config(conf, root)
        self.assertIn(f"root {root}\n", conf.read_text(encoding="utf-8"))
        self.assertEqual(parse_config(conf).root, root.resolve())

    def test_ensure_config_root_serializes_unicode_line_separators(self) -> None:
        root = self.base / "work\u2028folder"
        root.mkdir()
        conf = self.base / "unicode-line-root.conf"
        onboard.ensure_config_root(conf, root)
        self.assertIn("root-json", conf.read_text(encoding="utf-8"))
        self.assertEqual(parse_config(conf).root, root.resolve())

    def test_ensure_config_root_returns_the_validated_config_without_rereading(self) -> None:
        fresh = self.base / "validated-first-run.conf"
        real_parse = onboard.parse_config
        calls = 0

        def count_validations(path: Path, *, text: str | None = None):
            nonlocal calls
            calls += 1
            return real_parse(path, text=text)

        with mock.patch.object(onboard, "parse_config", side_effect=count_validations):
            result = onboard.ensure_config_root(fresh, self.root)
        self.assertEqual(calls, 1, "the generated config is validated before publication, then returned")
        self.assertEqual(result.root.resolve(), self.root.resolve())
        self.assertTrue(fresh.exists())
        self.assertEqual(parse_config(fresh).root.resolve(), self.root.resolve())

    def test_ensure_config_root_returns_its_validated_snapshot_if_file_changes_after_publication(self) -> None:
        fresh = self.base / "edited-first-run.conf"
        real_write = onboard._write_atomic

        def publish_then_edit(path: Path, text: str, **kwargs) -> None:
            real_write(path, text, **kwargs)
            path.write_text("root /external-edit\n", encoding="utf-8", newline="\n")

        with mock.patch.object(onboard, "_write_atomic", side_effect=publish_then_edit):
            result = onboard.ensure_config_root(fresh, self.root)
        self.assertEqual(result.root.resolve(), self.root.resolve())
        self.assertEqual(fresh.read_text(encoding="utf-8"), "root /external-edit\n")

    def test_ensure_config_root_keeps_published_file_when_staged_cleanup_fails(self) -> None:
        self.require_hard_links()
        fresh = self.base / "cleanup-fails.conf"
        real_unlink = Path.unlink
        config = None

        def fail_cleanup(path: Path, *args, **kwargs) -> None:
            if path.parent == fresh.parent and path.name.startswith(f".{fresh.name}.") and path.suffix == ".tmp":
                raise OSError("cleanup failed")
            real_unlink(path, *args, **kwargs)

        with (
            mock.patch.object(Path, "unlink", fail_cleanup),
            mock.patch("builtins.print") as warning,
        ):
            config = onboard.ensure_config_root(fresh, self.root)
        self.assertEqual(config.root.resolve(), self.root.resolve())
        self.assertTrue(fresh.exists())
        warning.assert_called_once()

    def test_ensure_config_root_does_not_replace_a_file_created_during_save(self) -> None:
        fresh = self.base / "raced-first-run.conf"
        competing = f"root {self.root}\nprofile editor 2\n"
        real_write = onboard._write_atomic

        def create_competing_file(path: Path, text: str, **kwargs) -> None:
            if path == fresh:
                fresh.write_text(competing, encoding="utf-8", newline="\n")
            real_write(path, text, **kwargs)

        with mock.patch.object(onboard, "_write_atomic", side_effect=create_competing_file):
            with self.assertRaisesRegex(ConfigError, "created while saving"):
                onboard.ensure_config_root(fresh, self.root)
        self.assertEqual(fresh.read_text(encoding="utf-8"), competing)

    def test_set_mapping_rejects_stale_page_unknown_profile_and_bad_paths(self) -> None:
        onboard.add_mapping(self.conf, "team", 2, "app")
        for repo, profile, previous in [
            ("app", "team", None),
            ("app", "missing", "team"),
            ("../outside", "team", None),
            ("app\nrepo other team", "team", None),
            (".", "team", None),
        ]:
            with self.subTest(repo=repo, profile=profile), self.assertRaises(ConfigError):
                onboard.set_mapping(self.conf, repo, profile, previous)

    @unittest.skipIf(os.name == "nt", "Windows treats drive-prefixed names as rooted paths")
    def test_set_mapping_rejects_drive_prefixed_relative_checkout(self) -> None:
        (self.root / "C:app" / ".git").mkdir(parents=True)
        with self.assertRaisesRegex(ConfigError, "cannot be represented"):
            onboard.set_mapping(self.conf, "C:app", "team", None)

    @unittest.skipIf(os.name == "nt", "Windows disallows these checkout names")
    def test_set_mapping_rejects_checkout_keys_that_change_when_serialized(self) -> None:
        for name in ("padded ", "projects\\app", "line\u2028break"):
            with self.subTest(name=name):
                (self.root / name / ".git").mkdir(parents=True)
                with self.assertRaisesRegex(ConfigError, "cannot be represented|without line breaks"):
                    onboard.set_mapping(self.conf, f"./{name}", "team", None)

    def test_set_mapping_refuses_a_config_changed_between_parse_and_rewrite(self) -> None:
        original = self.conf.read_text(encoding="utf-8") + "repo app team\n"
        self.conf.write_text(original, encoding="utf-8", newline="\n")
        onboard.add_profile(self.conf, "other", 2)
        original = self.conf.read_text(encoding="utf-8")
        changed = original.replace("repo app team", "repo app other")
        real_read = onboard._read_config_text
        calls = 0

        def read_with_competing_edit(path: Path) -> str:
            nonlocal calls
            calls += 1
            if calls == 2:
                self.conf.write_text(changed, encoding="utf-8", newline="\n")
            return real_read(path)

        with mock.patch.object(onboard, "_read_config_text", side_effect=read_with_competing_edit):
            with self.assertRaisesRegex(ConfigError, "configuration changed"):
                onboard.set_mapping(self.conf, "app", "other", "team")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), changed)

    def test_config_write_detects_manual_edit_after_backup_staging(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        competing = original + "# manual edit\n"
        backup = self.conf.with_name("profiles.conf.bak")
        previous_backup = "previous backup\n"
        backup.write_text(previous_backup, encoding="utf-8", newline="\n")
        real_write = onboard._write_atomic

        def competing_edit(path: Path, text: str, **kwargs) -> None:
            real_write(path, text, **kwargs)
            if path != self.conf and path.name.startswith(".profiles.conf.bak."):
                self.conf.write_text(competing, encoding="utf-8", newline="\n")

        with mock.patch.object(onboard, "_write_atomic", side_effect=competing_edit):
            with self.assertRaisesRegex(ConfigError, "configuration changed"):
                onboard._write_config(self.conf, original, original + "profile other 2\n")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), competing)
        self.assertEqual(backup.read_text(encoding="utf-8"), previous_backup)

    def test_config_write_refuses_a_profile_added_by_the_publish_validator(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        backup = self.conf.with_name("profiles.conf.bak")
        backup.unlink(missing_ok=True)

        def append_profile_during_validation() -> None:
            with self.conf.open("a", encoding="utf-8") as handle:
                handle.write("profile team-b 5\n")

        with self.assertRaisesRegex(ConfigError, "configuration changed"):
            onboard._write_config(
                self.conf,
                original,
                original + "profile other 2\n",
                before_publish=append_profile_during_validation,
            )
        self.assertIn("profile team-b 5", self.conf.read_text(encoding="utf-8"))
        self.assertFalse(backup.exists() or backup.is_symlink())

    def test_config_write_warns_when_published_settings_leave_a_previous_backup_stage(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        backup = self.conf.with_name("profiles.conf.bak")
        backup.write_text("previous backup\n", encoding="utf-8", newline="\n")
        real_unlink = Path.unlink
        staged = []

        def fail_staged_backup_cleanup(path: Path, *args, **kwargs) -> None:
            if path.name.startswith(".profiles.conf.bak.previous."):
                staged.append(path)
                raise OSError("staged backup cleanup failed")
            real_unlink(path, *args, **kwargs)

        with (
            mock.patch.object(Path, "unlink", fail_staged_backup_cleanup),
            mock.patch("builtins.print") as warning,
        ):
            updated = onboard._write_config(self.conf, original, original + "profile other 2\n")
        self.assertEqual(updated.profiles["other"].limit, 2)
        self.assertEqual(self.conf.read_text(encoding="utf-8"), original + "profile other 2\n")
        warning.assert_called_once()
        self.assertIn("settings were published", warning.call_args.args[0])
        self.assertEqual(len(staged), 1)
        real_unlink(staged[0])

        staged.clear()
        original = self.conf.read_text(encoding="utf-8")

        with (
            mock.patch.object(Path, "unlink", fail_staged_backup_cleanup),
            mock.patch("builtins.print", side_effect=OSError("stderr unavailable")),
        ):
            updated = onboard._write_config(self.conf, original, original + "profile another 2\n")
        self.assertEqual(updated.profiles["another"].limit, 2)
        self.assertEqual(len(staged), 1)
        real_unlink(staged[0])

    def test_config_write_keeps_backup_error_when_staged_cleanup_fails(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        backup = self.conf.with_name("profiles.conf.bak")
        backup.write_text("previous backup\n", encoding="utf-8", newline="\n")
        real_unlink = Path.unlink
        real_replace = onboard.os.replace
        staged = []

        def fail_backup_publish(source: Path, destination: Path) -> None:
            if (
                destination == backup
                and source.name.startswith(".profiles.conf.bak.")
                and ".previous." not in source.name
            ):
                raise OSError("backup replacement failed")
            real_replace(source, destination)

        def fail_staged_backup_cleanup(path: Path, *args, **kwargs) -> None:
            if path.name.startswith(".profiles.conf.bak.") and ".previous." not in path.name:
                staged.append(path)
                raise OSError("staged backup cleanup failed")
            real_unlink(path, *args, **kwargs)

        with (
            mock.patch.object(onboard.os, "replace", side_effect=fail_backup_publish),
            mock.patch.object(Path, "unlink", fail_staged_backup_cleanup),
            mock.patch("builtins.print") as warning,
            self.assertRaisesRegex(OSError, "backup replacement failed"),
        ):
            onboard._write_config(self.conf, original, original + "profile other 2\n")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), original)
        self.assertEqual(backup.read_text(encoding="utf-8"), "previous backup\n")
        warning.assert_called_once()
        self.assertIn("settings were not published", warning.call_args.args[0])
        self.assertEqual(len(staged), 1)
        real_unlink(staged[0])

        staged.clear()
        with (
            mock.patch.object(onboard.os, "replace", side_effect=fail_backup_publish),
            mock.patch.object(Path, "unlink", fail_staged_backup_cleanup),
            mock.patch("builtins.print", side_effect=OSError("stderr unavailable")),
            self.assertRaisesRegex(OSError, "backup replacement failed"),
        ):
            onboard._write_config(self.conf, original, original + "profile other 2\n")
        self.assertEqual(len(staged), 1)
        real_unlink(staged[0])

    def test_config_write_does_not_publish_settings_when_backup_cannot_be_replaced(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        backup = self.conf.with_name("profiles.conf.bak")
        backup.mkdir()
        with self.assertRaises(OSError):
            onboard._write_config(self.conf, original, original + "profile other 2\n")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), original)
        self.assertTrue(backup.is_dir())

    def test_config_write_restores_previous_backup_when_replacement_fails_before_publish(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        backup = self.conf.with_name("profiles.conf.bak")
        backup.write_text("previous backup\n", encoding="utf-8", newline="\n")
        real_replace = onboard.os.replace

        def fail_config_publish(source: Path, destination: Path) -> None:
            if destination == self.conf:
                raise OSError("config replacement failed")
            real_replace(source, destination)

        with mock.patch.object(onboard.os, "replace", side_effect=fail_config_publish):
            with self.assertRaisesRegex(OSError, "config replacement failed"):
                onboard._write_config(self.conf, original, original + "profile other 2\n")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), original)
        self.assertEqual(backup.read_text(encoding="utf-8"), "previous backup\n")

    def test_config_write_restores_a_dangling_backup_symlink_without_reading_target(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        backup = self.conf.with_name("profiles.conf.bak")
        missing_target = self.base / "missing-previous-backup"
        try:
            backup.symlink_to(missing_target.name)
        except OSError as exc:
            unsupported = {errno.EACCES, errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP}
            if exc.errno in unsupported or getattr(exc, "winerror", None) == 1314:
                self.skipTest("the runner cannot create symlinks")
            raise
        real_write_atomic = onboard._write_atomic

        def fail_settings_publication(path: Path, *args, **kwargs):
            if path == self.conf:
                raise OSError("settings write failed")
            return real_write_atomic(path, *args, **kwargs)

        with mock.patch.object(onboard, "_write_atomic", side_effect=fail_settings_publication):
            with self.assertRaisesRegex(OSError, "settings write failed"):
                onboard._write_config(self.conf, original, original + "profile other 2\n")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), original)
        self.assertTrue(backup.is_symlink())
        self.assertEqual(backup.readlink(), Path(missing_target.name))
        self.assertFalse(missing_target.exists())

    def test_config_write_restores_previous_backup_when_backup_replace_is_interrupted(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        backup = self.conf.with_name("profiles.conf.bak")
        backup.write_text("previous backup\n", encoding="utf-8", newline="\n")
        real_replace = onboard.os.replace
        interrupted = False

        def publish_backup_then_interrupt(source: Path, destination: Path) -> None:
            nonlocal interrupted
            real_replace(source, destination)
            if destination == backup and source.name.startswith(".profiles.conf.bak.") and not interrupted:
                interrupted = True
                raise KeyboardInterrupt

        with mock.patch.object(onboard.os, "replace", side_effect=publish_backup_then_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                onboard._write_config(self.conf, original, original + "profile other 2\n")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), original)
        self.assertEqual(backup.read_text(encoding="utf-8"), "previous backup\n")

    def test_config_write_restores_previous_backup_when_interrupted_after_backup_replace(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        backup = self.conf.with_name("profiles.conf.bak")
        backup.write_text("previous backup\n", encoding="utf-8", newline="\n")
        real_write_atomic = onboard._write_atomic
        backup_during_publish: list[str] = []

        def interrupt_publication(path: Path, text: str, **kwargs) -> None:
            if path == self.conf:
                # The new backup is already in place here; Ctrl+C must still restore the previous one.
                backup_during_publish.append(backup.read_text(encoding="utf-8"))
                raise KeyboardInterrupt
            real_write_atomic(path, text, **kwargs)

        with mock.patch.object(onboard, "_write_atomic", side_effect=interrupt_publication):
            with self.assertRaises(KeyboardInterrupt):
                onboard._write_config(self.conf, original, original + "profile other 2\n")
        self.assertEqual(backup_during_publish, [original])
        self.assertEqual(self.conf.read_text(encoding="utf-8"), original)
        self.assertEqual(backup.read_text(encoding="utf-8"), "previous backup\n")

    def test_config_write_reports_backup_recovery_path_when_restore_fails(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        backup = self.conf.with_name("profiles.conf.bak")
        backup.write_text("previous backup\n", encoding="utf-8", newline="\n")
        real_replace = onboard.os.replace
        interrupted = False

        def fail_restore(source: Path, destination: Path) -> None:
            nonlocal interrupted
            if destination == backup and source.name.startswith(".profiles.conf.bak.previous."):
                raise OSError("restore failed")
            real_replace(source, destination)
            if destination == backup and source.name.startswith(".profiles.conf.bak.") and not interrupted:
                interrupted = True
                raise KeyboardInterrupt

        with mock.patch.object(onboard.os, "replace", side_effect=fail_restore):
            with self.assertRaisesRegex(ConfigError, "Recover it from") as error:
                onboard._write_config(self.conf, original, original + "profile other 2\n")
        recovery_path = Path(str(error.exception).split("Recover it from ", 1)[1].rstrip("."))
        self.assertEqual(recovery_path.read_text(encoding="utf-8"), "previous backup\n")

    def test_config_write_keeps_staged_backup_when_publication_check_cannot_decode_settings(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        backup = self.conf.with_name("profiles.conf.bak")
        backup.write_text("previous backup\n", encoding="utf-8", newline="\n")
        real_replace = onboard.os.replace

        def corrupt_settings_then_fail_publication(source: Path, destination: Path) -> None:
            if destination == self.conf:
                self.conf.write_bytes(b"profile team-a \xff\xfe broken\n")
                raise OSError("publication result unknown")
            real_replace(source, destination)

        with mock.patch.object(onboard.os, "replace", side_effect=corrupt_settings_then_fail_publication):
            with self.assertRaisesRegex(ConfigError, "Recover the previous backup from") as error:
                onboard._write_config(self.conf, original, original + "profile other 2\n")
        recovery_path = Path(str(error.exception).split("Recover the previous backup from ", 1)[1].rstrip("."))
        self.assertTrue(recovery_path.is_file(), "the staged previous backup survives an undecodable settings file")
        self.assertEqual(recovery_path.read_text(encoding="utf-8"), "previous backup\n")

    def test_config_write_reports_failure_when_new_backup_cannot_be_removed_after_interrupt(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        backup = self.conf.with_name("profiles.conf.bak")
        real_replace = onboard.os.replace
        real_unlink = Path.unlink

        def publish_then_interrupt(source: Path, destination: Path) -> None:
            real_replace(source, destination)
            if destination == backup and source.name.startswith(".profiles.conf.bak."):
                raise KeyboardInterrupt

        def fail_backup_unlink(path: Path, *args, **kwargs) -> None:
            if path == backup:
                raise OSError("backup cleanup failed")
            real_unlink(path, *args, **kwargs)

        with (
            mock.patch.object(onboard.os, "replace", side_effect=publish_then_interrupt),
            mock.patch.object(Path, "unlink", fail_backup_unlink),
        ):
            with self.assertRaisesRegex(OSError, "backup cleanup failed"):
                onboard._write_config(self.conf, original, original + "profile other 2\n")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), original)
        self.assertEqual(backup.read_text(encoding="utf-8"), original)

    def test_config_write_removes_new_backup_when_backup_replace_is_interrupted(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        backup = self.conf.with_name("profiles.conf.bak")
        real_replace = onboard.os.replace

        def publish_backup_then_interrupt(source: Path, destination: Path) -> None:
            real_replace(source, destination)
            if destination == backup and source.name.startswith(".profiles.conf.bak."):
                raise KeyboardInterrupt

        with mock.patch.object(onboard.os, "replace", side_effect=publish_backup_then_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                onboard._write_config(self.conf, original, original + "profile other 2\n")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), original)
        self.assertFalse(backup.exists())

    def test_config_write_keeps_backup_when_replace_published_then_raised(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        updated = original + "profile other 2\n"
        backup = self.conf.with_name("profiles.conf.bak")
        backup.write_text("previous backup\n", encoding="utf-8", newline="\n")
        real_replace = onboard.os.replace
        real_unlink = Path.unlink
        staged = []

        def publish_then_fail(source: Path, destination: Path) -> None:
            real_replace(source, destination)
            if destination == self.conf:
                raise OSError("replacement result unknown")

        def fail_previous_stage_cleanup(path: Path, *args, **kwargs) -> None:
            if ".previous." in path.name:
                staged.append(path)
                raise OSError("previous backup cleanup failed")
            real_unlink(path, *args, **kwargs)

        with (
            mock.patch.object(onboard.os, "replace", side_effect=publish_then_fail),
            mock.patch.object(Path, "unlink", fail_previous_stage_cleanup),
            mock.patch("builtins.print") as warning,
        ):
            with self.assertRaisesRegex(OSError, "replacement result unknown"):
                onboard._write_config(self.conf, original, updated)
        self.assertEqual(self.conf.read_text(encoding="utf-8"), updated)
        self.assertEqual(backup.read_text(encoding="utf-8"), original)
        warning.assert_called_once()
        self.assertIn("settings were published", warning.call_args.args[0])
        self.assertEqual(len(staged), 1)
        real_unlink(staged[0])

    def test_config_write_retains_previous_backup_when_publication_result_is_unknown(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        backup = self.conf.with_name("profiles.conf.bak")
        backup.write_text("previous backup\n", encoding="utf-8", newline="\n")
        real_replace = onboard.os.replace

        def publish_competing_then_fail(source: Path, destination: Path) -> None:
            if destination == self.conf:
                self.conf.write_text(original + "# competing edit\n", encoding="utf-8", newline="\n")
                raise OSError("replacement result unknown")
            real_replace(source, destination)

        with mock.patch.object(onboard.os, "replace", side_effect=publish_competing_then_fail):
            with self.assertRaisesRegex(ConfigError, "Recover the previous backup from") as error:
                onboard._write_config(self.conf, original, original + "profile other 2\n")
        recovery_path = Path(str(error.exception).split("Recover the previous backup from ", 1)[1].rstrip("."))
        self.assertEqual(recovery_path.read_text(encoding="utf-8"), "previous backup\n")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), original + "# competing edit\n")

    def test_config_write_retains_backup_when_publication_state_cannot_be_read(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        backup = self.conf.with_name("profiles.conf.bak")
        backup.write_text("previous backup\n", encoding="utf-8", newline="\n")
        real_read = onboard._read_config_text
        replacement_attempted = False
        real_replace = onboard.os.replace

        def fail_post_publication_read(path: Path) -> str:
            if path == self.conf and replacement_attempted:
                raise OSError("config cannot be read")
            return real_read(path)

        def fail_config_replace(source: Path, destination: Path) -> None:
            nonlocal replacement_attempted
            if destination == self.conf:
                replacement_attempted = True
                raise OSError("replacement result unknown")
            real_replace(source, destination)

        with (
            mock.patch.object(onboard, "_read_config_text", side_effect=fail_post_publication_read),
            mock.patch.object(onboard.os, "replace", side_effect=fail_config_replace),
        ):
            with self.assertRaisesRegex(ConfigError, "Recover the previous backup from") as error:
                onboard._write_config(self.conf, original, original + "profile other 2\n")
        recovery_path = Path(str(error.exception).split("Recover the previous backup from ", 1)[1].rstrip("."))
        self.assertTrue(replacement_attempted)
        self.assertEqual(recovery_path.read_text(encoding="utf-8"), "previous backup\n")

    def test_config_write_retains_backup_when_publication_state_cannot_be_decoded(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        backup = self.conf.with_name("profiles.conf.bak")
        backup.write_text("previous backup\n", encoding="utf-8", newline="\n")
        real_read = onboard._read_config_text
        replacement_attempted = False
        real_replace = onboard.os.replace

        def fail_post_publication_read(path: Path) -> str:
            if path == self.conf and replacement_attempted:
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid byte")
            return real_read(path)

        def fail_config_replace(source: Path, destination: Path) -> None:
            nonlocal replacement_attempted
            if destination == self.conf:
                replacement_attempted = True
                raise OSError("replacement result unknown")
            real_replace(source, destination)

        with (
            mock.patch.object(onboard, "_read_config_text", side_effect=fail_post_publication_read),
            mock.patch.object(onboard.os, "replace", side_effect=fail_config_replace),
        ):
            with self.assertRaisesRegex(ConfigError, "Recover the previous backup from") as error:
                onboard._write_config(self.conf, original, original + "profile other 2\n")
        recovery_path = Path(str(error.exception).split("Recover the previous backup from ", 1)[1].rstrip("."))
        self.assertTrue(replacement_attempted)
        self.assertEqual(recovery_path.read_text(encoding="utf-8"), "previous backup\n")

    def test_config_write_propagates_unreadable_publication_without_a_previous_backup(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        real_read = onboard._read_config_text
        replacement_attempted = False
        real_replace = onboard.os.replace

        def fail_post_publication_read(path: Path) -> str:
            if path == self.conf and replacement_attempted:
                raise OSError("config cannot be read")
            return real_read(path)

        def fail_config_replace(source: Path, destination: Path) -> None:
            nonlocal replacement_attempted
            if destination == self.conf:
                replacement_attempted = True
                raise OSError("replacement result unknown")
            real_replace(source, destination)

        with (
            mock.patch.object(onboard, "_read_config_text", side_effect=fail_post_publication_read),
            mock.patch.object(onboard.os, "replace", side_effect=fail_config_replace),
        ):
            with self.assertRaisesRegex(OSError, "config cannot be read"):
                onboard._write_config(self.conf, original, original + "profile other 2\n")
        self.assertTrue(replacement_attempted)

    def test_config_write_propagates_unknown_publication_without_a_previous_backup(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        real_replace = onboard.os.replace

        def publish_competing_then_fail(source: Path, destination: Path) -> None:
            if destination == self.conf:
                self.conf.write_text(original + "# competing edit\n", encoding="utf-8", newline="\n")
                raise OSError("replacement result unknown")
            real_replace(source, destination)

        with mock.patch.object(onboard.os, "replace", side_effect=publish_competing_then_fail):
            with self.assertRaisesRegex(OSError, "replacement result unknown"):
                onboard._write_config(self.conf, original, original + "profile other 2\n")
        self.assertIn("# competing edit", self.conf.read_text(encoding="utf-8"))

    def test_config_write_removes_a_new_backup_when_settings_conflict(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        competing = original + "# manual edit\n"
        real_write = onboard._write_atomic

        def competing_edit(path: Path, text: str, **kwargs) -> None:
            real_write(path, text, **kwargs)
            if path != self.conf and path.name.startswith(".profiles.conf.bak."):
                self.conf.write_text(competing, encoding="utf-8", newline="\n")

        with mock.patch.object(onboard, "_write_atomic", side_effect=competing_edit):
            with self.assertRaisesRegex(ConfigError, "configuration changed"):
                onboard._write_config(self.conf, original, original + "profile other 2\n")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), competing)
        self.assertFalse(self.conf.with_name("profiles.conf.bak").exists())

    def test_config_write_keeps_the_pre_edit_backup_if_publication_then_interrupts(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        updated = original + "profile other 2\n"
        backup = self.conf.with_name("profiles.conf.bak")
        real_write = onboard._write_atomic

        def publish_then_interrupt(path: Path, text: str, **kwargs) -> None:
            real_write(path, text, **kwargs)
            if path == self.conf:
                raise KeyboardInterrupt

        with mock.patch.object(onboard, "_write_atomic", side_effect=publish_then_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                onboard._write_config(self.conf, original, updated)
        self.assertEqual(self.conf.read_text(encoding="utf-8"), updated)
        self.assertEqual(backup.read_text(encoding="utf-8"), original)

    def test_config_write_preserves_staged_previous_backup_if_rollback_fails(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        competing = original + "# manual edit\n"
        backup = self.conf.with_name("profiles.conf.bak")
        backup.write_text("previous backup\n", encoding="utf-8", newline="\n")
        real_write = onboard._write_atomic
        real_replace = onboard.os.replace

        def competing_edit(path: Path, text: str, **kwargs) -> None:
            if path == self.conf:
                self.conf.write_text(competing, encoding="utf-8", newline="\n")
            real_write(path, text, **kwargs)

        def fail_restore(source: Path, destination: Path) -> None:
            if destination == backup and source.name.startswith(".profiles.conf.bak.previous."):
                raise OSError("restore failed")
            real_replace(source, destination)

        with (
            mock.patch.object(onboard, "_write_atomic", side_effect=competing_edit),
            mock.patch.object(onboard.os, "replace", side_effect=fail_restore),
        ):
            with self.assertRaisesRegex(ConfigError, "Recover it from") as error:
                onboard._write_config(self.conf, original, original + "profile other 2\n")
        recovery_path = Path(str(error.exception).split("Recover it from ", 1)[1].rstrip("."))
        self.assertEqual(recovery_path.read_text(encoding="utf-8"), "previous backup\n")

    def test_config_write_reports_backup_rollback_failure_without_a_previous_backup(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        competing = original + "# manual edit\n"
        backup = self.conf.with_name("profiles.conf.bak")
        real_write = onboard._write_atomic
        real_unlink = Path.unlink

        def competing_edit(path: Path, text: str, **kwargs) -> None:
            if path == self.conf:
                self.conf.write_text(competing, encoding="utf-8", newline="\n")
            real_write(path, text, **kwargs)

        def fail_backup_unlink(path: Path, *args, **kwargs) -> None:
            if path == backup:
                raise OSError("backup removal failed")
            real_unlink(path, *args, **kwargs)

        with (
            mock.patch.object(onboard, "_write_atomic", side_effect=competing_edit),
            mock.patch.object(Path, "unlink", fail_backup_unlink),
        ):
            with self.assertRaisesRegex(OSError, "backup removal failed"):
                onboard._write_config(self.conf, original, original + "profile other 2\n")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), competing)
        self.assertTrue(backup.exists())

    def test_config_write_ignores_an_already_removed_staged_previous_backup(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        backup = self.conf.with_name("profiles.conf.bak")
        backup.write_text("previous backup\n", encoding="utf-8", newline="\n")
        real_unlink = Path.unlink
        removed_staged_backup = False

        def remove_then_report_missing(path: Path, *args, **kwargs) -> None:
            nonlocal removed_staged_backup
            if path.name.startswith(".profiles.conf.bak.previous."):
                real_unlink(path, *args, **kwargs)
                removed_staged_backup = True
                raise FileNotFoundError(path)
            real_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", remove_then_report_missing):
            updated = original + "profile other 2\n"
            result = onboard._write_config(self.conf, original, updated)
        self.assertTrue(removed_staged_backup)
        self.assertIn("other", result.profiles)
        self.assertEqual(self.conf.read_text(encoding="utf-8"), updated)
        self.assertEqual(backup.read_text(encoding="utf-8"), original)

    def test_config_write_race_detection_is_best_effort_for_manual_edit_after_check(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        updated = original + "profile other 2\n"
        competing = original + "# manual edit in the check-to-replace window\n"
        real_replace = onboard.os.replace

        def edit_after_check(source: Path, destination: Path) -> None:
            if destination == self.conf:
                self.conf.write_text(competing, encoding="utf-8", newline="\n")
            real_replace(source, destination)

        with mock.patch.object(onboard.os, "replace", side_effect=edit_after_check):
            result = onboard._write_config(self.conf, original, updated)

        self.assertIn("other", result.profiles)
        # Manual editors do not coordinate with Fluffle's lock; a write after the content check
        # can be replaced. The check detects observed changes, but cannot guarantee preservation.
        self.assertEqual(self.conf.read_text(encoding="utf-8"), updated)

    def test_config_validation_failure_preserves_a_newer_manual_edit(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        updated = original + "unknown invalid\n"
        competing = original + "profile editor-added 2\n"

        def editor_write_then_fail(_path: Path, *, text: str) -> None:
            self.conf.write_text(competing, encoding="utf-8", newline="\n")
            raise ConfigError("invalid generated version")

        with mock.patch.object(onboard, "parse_config", side_effect=editor_write_then_fail):
            with self.assertRaisesRegex(ConfigError, "invalid generated version"):
                onboard._write_config(self.conf, original, updated)
        self.assertEqual(self.conf.read_text(encoding="utf-8"), competing)

    def test_config_write_preserves_an_edit_after_validation(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        updated = original + "# dashboard version\n"
        competing = original + "# editor version\n"
        backup = self.conf.with_name(self.conf.name + ".bak")
        previous_backup = "previous backup\n"
        backup.write_text(previous_backup, encoding="utf-8", newline="\n")

        def validate_then_edit(_path: Path, *, text: str):
            config = parse_config(self.conf, text=text)
            self.conf.write_text(competing, encoding="utf-8", newline="\n")
            return config

        with mock.patch.object(onboard, "parse_config", side_effect=validate_then_edit):
            with self.assertRaisesRegex(ConfigError, "configuration changed"):
                onboard._write_config(self.conf, original, updated)
        self.assertEqual(self.conf.read_text(encoding="utf-8"), competing)
        self.assertEqual(backup.read_text(encoding="utf-8"), previous_backup)

    def test_set_mapping_refuses_the_configuration_root_itself(self) -> None:
        (self.root / ".git").mkdir()
        with self.assertRaisesRegex(ConfigError, "cannot be mapped"):
            onboard.set_mapping(self.conf, ".", "team", None)

    def test_set_mapping_requires_git_repo_and_handles_normalized_records(self) -> None:
        with self.assertRaises(ConfigError):
            onboard.set_mapping(self.conf, "missing", "team", None)
        (self.root / "existing-not-git").mkdir()
        with self.assertRaisesRegex(ConfigError, "not a Git repository"):
            onboard.set_mapping(self.conf, "existing-not-git", "team", None)
        self.conf.write_text(
            f"root {self.root}\nprofile team 2\nprofile other 2\nrepo app/. team\n", encoding="utf-8", newline="\n"
        )
        result = onboard.set_mapping(self.conf, "app", "other", "team")
        self.assertEqual(result.repos["app"].profile, "other")

    def test_set_mapping_holds_lock_and_restores_on_validation_failure(self) -> None:
        onboard.add_mapping(self.conf, "team", 2, "app")
        onboard.add_profile(self.conf, "other", 2)
        original = self.conf.read_text(encoding="utf-8")
        active_id = None
        next_id = 0
        read_ids = []
        write_id = None

        @contextlib.contextmanager
        def tracked_lock(path: Path):
            nonlocal active_id, next_id
            self.assertEqual(path, self.conf.with_name(self.conf.name + ".lock"))
            next_id += 1
            active_id = next_id
            try:
                yield
            finally:
                active_id = None

        real_read = onboard._read_config_text

        def checked_read(path: Path) -> str:
            nonlocal read_ids
            self.assertIsNotNone(active_id, "mapping read must happen while the lock context is active")
            read_ids.append(active_id)
            return real_read(path)

        real_write = onboard._write_config

        def checked_write(*args, **kwargs):
            nonlocal write_id
            self.assertIsNotNone(active_id, "mapping publication must happen while the lock context is active")
            write_id = active_id
            return real_write(*args, **kwargs)

        with (
            mock.patch.object(onboard, "file_lock", side_effect=tracked_lock),
            mock.patch.object(onboard, "_read_config_text", side_effect=checked_read),
            mock.patch.object(onboard, "_write_config", side_effect=checked_write),
        ):
            onboard.set_mapping(self.conf, "app", "other", "team")
        self.assertTrue(read_ids)
        self.assertIsNotNone(write_id)
        self.assertEqual(set(read_ids), {write_id}, "the mapping read and publication share one lock acquisition")
        changed = self.conf.read_text(encoding="utf-8")
        self.assertNotEqual(changed, original)

        real_parse = onboard.parse_config
        injected_error = ConfigError("candidate validation rejected")

        def reject_return_mapping(path: Path, *, text: str | None = None):
            if text is not None and "repo app team\n" in text:
                self.assertEqual(self.conf.read_text(encoding="utf-8"), changed)
                raise injected_error
            return real_parse(path, text=text)

        with mock.patch.object(onboard, "parse_config", side_effect=reject_return_mapping) as parse:
            with self.assertRaisesRegex(ConfigError, "candidate validation rejected"):
                onboard.set_mapping(self.conf, "app", "team", "other")
        self.assertGreaterEqual(parse.call_count, 2)
        self.assertEqual(self.conf.read_text(encoding="utf-8"), changed)

    def test_create_config_refuses_to_overwrite(self) -> None:
        with self.assertRaises(ConfigError):
            onboard.create_config(self.conf, self.root)
        fresh = self.base / "new" / "profiles.conf"
        onboard.create_config(fresh, self.root)
        self.assertEqual(parse_config(fresh).root, self.root.resolve())

    @unittest.skipUnless(os.name == "posix", "POSIX directory permissions")
    def test_private_user_config_directory_is_owner_only(self) -> None:
        folder = self.base / ".fluffle"
        config = folder / "profiles.conf"
        onboard.create_config(config, self.root, private_parent=True)
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(config.stat().st_mode & 0o777, 0o600)


class AddCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "code"
        (self.root / "app" / ".git").mkdir(parents=True)
        self.conf = self.base / "profiles.conf"
        self.conf.write_text(f"root {self.root}\nprofile alice 3\n", encoding="utf-8", newline="\n")

    def run_add(self, *extra: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = main(
                [
                    "--config",
                    str(self.conf),
                    "--state-dir",
                    str(self.base / "state"),
                    "add",
                    str(self.root / "app"),
                    *extra,
                ]
            )
        return rc, out.getvalue()

    def test_matching_owner_is_onboarded_without_a_profile_flag(self) -> None:
        with (
            mock.patch.object(onboard, "origin_slug", return_value=("alice", "app")),
            mock.patch.object(onboard, "gh_identity", return_value=IDENTITY),
            mock.patch("fluffle.cli._logged_in", return_value=(True, None)),
        ):
            rc, _ = self.run_add("--yes")
        self.assertEqual(rc, 0)
        config = parse_config(self.conf)
        self.assertEqual(config.repos["app"].profile, "alice")

    def test_unrelated_owner_needs_an_explicit_profile(self) -> None:
        err = io.StringIO()
        with (
            mock.patch.object(onboard, "origin_slug", return_value=("someone-else", "app")),
            mock.patch.object(onboard, "gh_identity", return_value=IDENTITY),
            contextlib.redirect_stderr(err),
        ):
            rc = main(
                [
                    "--config",
                    str(self.conf),
                    "--state-dir",
                    str(self.base / "state"),
                    "add",
                    str(self.root / "app"),
                    "--yes",
                ]
            )
        self.assertEqual(rc, 2)
        self.assertIn("--profile", err.getvalue())
        self.assertNotIn("repo app", self.conf.read_text(encoding="utf-8"))

    def test_gh_not_signed_in_still_allows_an_explicit_profile(self) -> None:
        with (
            mock.patch.object(onboard, "origin_slug", return_value=("alice", "app")),
            mock.patch.object(onboard, "gh_identity", side_effect=onboard.GhError("gh is not signed in")),
            mock.patch("fluffle.cli._logged_in", return_value=(True, None)),
        ):
            rc, _ = self.run_add("--profile", "alice", "--yes")
        self.assertEqual(rc, 0)
        self.assertEqual(parse_config(self.conf).repos["app"].profile, "alice")

    def test_add_maps_an_unmatched_github_owner_to_an_existing_coderabbit_profile(self) -> None:
        with self.conf.open("a", encoding="utf-8") as handle:
            handle.write("profile free-account 4\n")
        with (
            mock.patch.object(
                onboard, "origin_slug", side_effect=AssertionError("owner lookup is not needed")
            ) as origin_lookup,
            mock.patch.object(
                onboard, "gh_identity", side_effect=AssertionError("GitHub matching is not needed")
            ) as identity_lookup,
            mock.patch("fluffle.cli._logged_in", return_value=(True, None)),
        ):
            rc, output = self.run_add("--profile", "free-account", "--yes")
        self.assertEqual(rc, 0)
        origin_lookup.assert_not_called()
        identity_lookup.assert_not_called()
        self.assertIn("existing profile", output)
        config = parse_config(self.conf)
        self.assertEqual(config.repos["app"].profile, "free-account")
        self.assertEqual(config.profiles["free-account"].limit, 4)

    def test_declining_the_confirmation_changes_nothing(self) -> None:
        with (
            mock.patch.object(onboard, "origin_slug", return_value=("alice", "app")),
            mock.patch.object(onboard, "gh_identity", return_value=IDENTITY),
            mock.patch("fluffle.cli.Confirm.ask", return_value=False),
        ):
            rc, _ = self.run_add()
        self.assertEqual(rc, 0)
        self.assertNotIn("repo app", self.conf.read_text(encoding="utf-8"))


class AliasTests(unittest.TestCase):
    def test_short_names_map_to_their_commands(self) -> None:
        from fluffle.cli import parse_argv

        self.assertEqual(parse_argv(["runs"]).command, "history")
        self.assertEqual(parse_argv(["dash"]).command, "dashboard")
        self.assertEqual(parse_argv(["check"]).command, "check-config")
        self.assertIsNone(parse_argv([]).command)


if __name__ == "__main__":
    unittest.main()


class SettingsRecordTests(unittest.TestCase):
    def test_state_and_context_records_are_read(self) -> None:
        from fluffle.config import parse_config

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "code").mkdir()
            conf = base / "profiles.conf"
            conf.write_text(
                f"root {base / 'code'}\nstate state-dir\ncontext colima-x\nprofile p 3\n",
                encoding="utf-8",
                newline="\n",
            )
            config = parse_config(conf)
            self.assertEqual(config.state_dir, (base / "state-dir").resolve())
            self.assertEqual(config.docker_context, "colima-x")

    def test_missing_records_default_to_none(self) -> None:
        from fluffle.config import parse_config

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "code").mkdir()
            conf = base / "profiles.conf"
            conf.write_text(f"root {base / 'code'}\n", encoding="utf-8", newline="\n")
            config = parse_config(conf)
            self.assertIsNone(config.state_dir)
            self.assertIsNone(config.docker_context)

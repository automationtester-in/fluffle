"""Onboarding: GitHub remote parsing, owner matching, the settings writes and backups, and the 'fluffle add' flow."""

from __future__ import annotations

import contextlib
import errno
import io
import os
import tempfile
import unittest
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest import mock

from fluffle import onboard
from fluffle.cli import main
from fluffle.config import ConfigError, parse_config, parse_legacy_config
from tests.support import toml_path, toml_settings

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

    def test_remotes_on_other_hosts_say_where_they_are(self) -> None:
        # Built from parts, so that the personal-data scan does not take a remote for an email address.
        gitlab, shouted, bitbucket, github = "gitlab.com", "GitLab.com", "bitbucket.org", "github.com"
        aliases = {"work-lab": "gitlab.com", "g": "gitlab.com", "gh-alias.example": "github.com"}
        cases = {
            f"git@{gitlab}:team/app.git": ("on GitLab, owned by 'team'", "team"),
            "https://gitlab.com/team/sub/app.git": ("on GitLab, owned by 'team'", "team"),
            "git@work-lab:team/app.git": ("on GitLab, owned by 'team'", "team"),
            f"ssh://git@{shouted}:22/team/app": ("on GitLab, owned by 'team'", "team"),
            f"https://alice-example@{bitbucket}/space/app.git": ("on Bitbucket, owned by 'space'", "space"),
            "git@g:team/app.git": ("on GitLab, owned by 'team'", "team"),
            f"git@altssh.{gitlab}:team/app.git": ("on GitLab, owned by 'team'", "team"),
            f"ssh://git@altssh.{bitbucket}:443/space/app.git": ("on Bitbucket, owned by 'space'", "space"),
            "https://gitlab.com/odd": ("on GitLab", None),
            "https://gitlab.com///team/app.git": ("on GitLab", None),
            # Another host may put anything first in the path, such as Bitbucket Server's /scm/.
            "https://git.example.com:8443/scm/team/app.git": ("on git.example.com", None),
            "https://work-lab/team/app.git": ("on work-lab", None),  # HTTPS does not use SSH aliases
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(onboard.parse_other_remote(url, lambda host: aliases.get(host, host)), expected)
        for url in [
            f"git@{github}:owner/app.git",
            f"ssh://git@ssh.{github}:443/owner/app.git",
            "codecommit::us-east-1://profile/app",
            "git@gh-alias.example:owner/app.git",
            "/local/path",
            "../app",
            "C:/code/app",
            "file:///srv/app.git",
            "",
        ]:
            with self.subTest(url=url):
                self.assertIsNone(onboard.parse_other_remote(url, lambda host: aliases.get(host, host)))

    def test_a_sign_in_inside_a_remote_is_not_repeated(self) -> None:
        gitlab = "gitlab.com"
        for url in [
            f"https://alice:pass-word@{gitlab}/team/app",
            f"https://pass-word@{'git.example.com'}/team/app",
            f"https://{gitlab}/alice:pass-word@{gitlab}/team/app",  # pasted twice
            f"pass-word:x-oauth-basic@{gitlab}/team/app",  # without https://
            f"https://alice:p@pass-word/more@{gitlab}/team/app",  # a password with @ and / in it
        ]:
            with self.subTest(url=url):
                self.assertNotIn("pass-word", str(onboard.parse_other_remote(url, lambda host: host)))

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
        self.conf = self.base / "config.toml"
        self.lines = f"root {self.root}\nprofile team 2\n"
        self.conf.write_text(toml_settings(self.lines), encoding="utf-8", newline="\n")

    def backups(self) -> list[Path]:
        folder = self.base / "backups"
        return sorted(folder.iterdir()) if folder.is_dir() else []

    def write(self, lines: str) -> str:
        """Write compact records as TOML settings and return the text."""
        text = toml_settings(lines)
        self.conf.write_text(text, encoding="utf-8", newline="\n")
        return text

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
        self.conf.write_bytes(toml_settings(self.lines).encode() + b"# \xff\n")
        with self.assertRaisesRegex(ConfigError, "settings file is not valid UTF-8"):
            onboard.add_profile(self.conf, "new", 3)
        with self.assertRaisesRegex(ConfigError, "settings file is not valid UTF-8"):
            onboard.add_mapping(self.conf, "team", 2, "app")

    def test_profile_publish_hook_refuses_a_setting_changed_during_the_write(self) -> None:
        original = self.write(self.lines + "context ctx-a\n")
        changed = original.replace('context = "ctx-a"', 'context = "ctx-b"')
        seen: list[str | None] = []

        def validate(current) -> None:
            seen.append(current.docker_context)
            if len(seen) == 1:
                # The first hook runs before the backup is staged. Editing the file here makes the
                # write refuse before publication, whichever check sees the edit first.
                self.conf.write_text(changed, encoding="utf-8", newline="\n")
            if current.docker_context != "ctx-a":
                raise ConfigError("the Docker context changed in the settings file")

        with self.assertRaises(ConfigError):
            onboard.add_profile(self.conf, "fresh", 3, validate_config=validate)
        self.assertEqual(self.conf.read_text(encoding="utf-8"), changed)
        self.assertNotIn("fresh", self.conf.read_text(encoding="utf-8"))
        self.assertEqual(self.backups(), [])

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
            parse_config(source, text=toml_settings(self.lines))

    def test_config_write_validation_failure_keeps_other_backups_and_removes_its_own(self) -> None:
        folder = self.base / "backups"
        folder.mkdir()
        unrelated = folder / "config.20000101T000000Z.toml"
        unrelated.write_text("operator backup\n", encoding="utf-8", newline="\n")
        original = self.conf.read_text(encoding="utf-8")

        def fail() -> None:
            raise ConfigError("settings target changed")

        with self.assertRaisesRegex(ConfigError, "settings target changed"):
            onboard._write_config(
                self.conf, original, toml_settings(self.lines + "profile other 2\n"), before_publish=fail
            )
        self.assertEqual(self.backups(), [unrelated])
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "operator backup\n")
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
            self.assertRaisesRegex(ConfigError, "rename failed"),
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
        original = self.conf.read_text(encoding="utf-8")
        backup = onboard.add_mapping(self.conf, "newprof", 4, "app")
        config = parse_config(self.conf)
        self.assertEqual(config.profiles["newprof"].limit, 4)
        self.assertEqual(config.repos["app"].profile, "newprof")
        self.assertEqual(self.backups(), [backup])
        self.assertEqual(backup.read_text(encoding="utf-8"), original)
        self.assertRegex(backup.name, r"^config\.\d{8}T\d{6}Z\.toml$")

    def test_resolve_repo_preserves_redundant_relative_tilde_prefix(self) -> None:
        repo = self.root / "~" / "app"
        (repo / ".git").mkdir(parents=True)
        self.assertEqual(onboard.resolve_repo(self.root.resolve(), ".//~/app", config_file=self.conf), repo.resolve())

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
        before = self.backups()
        self.assertIsNone(onboard.add_mapping(self.conf, "team", 2, "app"))
        self.assertEqual(self.backups(), before)

    def test_repo_mapped_to_another_profile_is_not_moved(self) -> None:
        onboard.add_mapping(self.conf, "team", 2, "app")
        with self.assertRaisesRegex(ConfigError, "already mapped to profile 'team'.*To move it"):
            onboard.add_mapping(self.conf, "other", 2, "app")

    def test_a_move_applies_only_to_the_profile_the_person_agreed_to_move_from(self) -> None:
        onboard.add_mapping(self.conf, "team", 2, "app")
        with self.assertRaisesRegex(ConfigError, "already mapped to profile 'team'"):
            onboard.add_mapping(self.conf, "other", 2, "app", move_from="someone")
        self.assertIsNotNone(onboard.add_mapping(self.conf, "other", 2, "app", move_from="team"))
        self.assertEqual(parse_config(self.conf).repos["app"].profile, "other")

    def test_a_mapping_is_refused_when_the_root_changed_after_the_checkout_was_shown(self) -> None:
        shown = parse_config(self.conf).root
        onboard.add_mapping(self.conf, "team", 2, "app", expected_root=shown)
        other = self.root.parent / "other-root"
        (other / "app/.git").mkdir(parents=True)
        onboard.set_root(self.conf, other.resolve())
        before = self.conf.read_text(encoding="utf-8")
        for rel, move_from in (("app", "team"), ("fresh", None)):
            with self.subTest(rel=rel), self.assertRaisesRegex(ConfigError, "root folder changed to .*Nothing changed"):
                onboard.add_mapping(self.conf, "other", 2, rel, move_from=move_from, expected_root=shown)
        with self.assertRaisesRegex(ConfigError, "root folder changed to .*Nothing changed"):
            onboard.remove_mapping(self.conf, "app", expected_root=shown)
        self.assertEqual(self.conf.read_text(encoding="utf-8"), before)

    def test_checkouts_that_differ_only_in_case_are_different(self) -> None:
        with mock.patch.object(onboard, "Path", PureWindowsPath):
            for shown, same in (("C:/code/app", True), ("C:/code/App", False), ("code/app", False)):
                with self.subTest(shown=shown):
                    self.assertIs(onboard.is_checkout(PureWindowsPath("C:/code/app"), shown), same)

    def test_saves_compare_the_checkout_and_the_root_with_is_checkout(self) -> None:
        # Path equality ignores case on Windows, so each comparison has to go through is_checkout.
        checkout = (self.root / "app").resolve()
        shown = parse_config(self.conf).root
        real = onboard.is_checkout
        for changed, message in ((checkout, "The checkout changed"), (shown, "configured root changed")):
            with (
                self.subTest(changed=changed),
                mock.patch.object(
                    onboard,
                    "is_checkout",
                    side_effect=lambda one, two, changed=changed: one != changed and real(one, two),
                ),
                self.assertRaisesRegex(ConfigError, message),
            ):
                onboard.set_mapping(self.conf, "app", "team", None, expected_checkout=str(checkout))
        with (
            mock.patch.object(onboard, "is_checkout", return_value=False),
            self.assertRaisesRegex(ConfigError, "already configured"),
        ):
            onboard.ensure_config_root(self.conf, shown)

    def test_roots_that_differ_only_in_case_are_different(self) -> None:
        config = mock.Mock(root=PureWindowsPath("C:/code"))
        onboard._refuse_changed_root(config, PureWindowsPath("C:/code"))
        with self.assertRaisesRegex(ConfigError, "root folder changed to"):
            onboard._refuse_changed_root(config, PureWindowsPath("C:/Code"))

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_a_move_is_refused_when_the_checkout_was_replaced_after_it_was_shown(self) -> None:
        onboard.add_mapping(self.conf, "team", 2, "app")
        before = self.conf.read_text(encoding="utf-8")
        shown = parse_config(self.conf).root
        app, other = self.root / "app", self.root / "other"
        (app / ".git").mkdir(parents=True, exist_ok=True)
        (other / ".git").mkdir(parents=True, exist_ok=True)

        def replace_checkout() -> None:
            app.rename(self.root / "moved")
            app.symlink_to(other)

        real_write_backup = onboard._write_backup

        def replaced_during_the_save(*args, **kwargs):
            replace_checkout()
            return real_write_backup(*args, **kwargs)

        def move() -> None:
            onboard.add_mapping(self.conf, "other", 2, "app", move_from="team", expected_root=shown)

        with (
            mock.patch.object(onboard, "_write_backup", side_effect=replaced_during_the_save),
            self.assertRaisesRegex(ConfigError, "checkout 'app' changed. Nothing changed"),
        ):
            move()
        with self.assertRaisesRegex(ConfigError, "checkout 'app' changed. Nothing changed"):
            move()  # already replaced when the settings are read
        self.assertEqual(self.conf.read_text(encoding="utf-8"), before)

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_a_mapping_is_not_saved_when_the_root_symlink_moves_during_the_save(self) -> None:
        onboard.add_mapping(self.conf, "team", 2, "app")
        link, other = self.root.parent / "current", self.root.parent / "other-root"
        (other / "app/.git").mkdir(parents=True)
        settings = onboard.load_document(self.conf.read_text(encoding="utf-8"))
        settings["root"] = str(link)
        before = onboard.render_settings(settings)
        self.conf.write_text(before, encoding="utf-8")
        real_write_backup = onboard._write_backup

        def link_moves(*args, **kwargs):
            link.unlink()
            link.symlink_to(other)
            return real_write_backup(*args, **kwargs)

        for name, save in (
            ("move", lambda: onboard.add_mapping(self.conf, "other", 2, "app", move_from="team")),
            ("remove", lambda: onboard.remove_mapping(self.conf, "app")),
        ):
            link.unlink(missing_ok=True)
            link.symlink_to(self.root)
            with (
                self.subTest(name),
                mock.patch.object(onboard, "_write_backup", side_effect=link_moves),
                self.assertRaisesRegex(ConfigError, "root folder changed to .*Nothing changed"),
            ):
                save()
            self.assertEqual(self.conf.read_text(encoding="utf-8"), before)

    def test_a_move_is_refused_when_the_mapping_is_gone(self) -> None:
        onboard.add_profile(self.conf, "other", 2)
        before = self.conf.read_text(encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "no longer mapped to profile 'team'. Nothing changed"):
            onboard.add_mapping(self.conf, "other", 2, "gone", move_from="team")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), before)

    def test_remove_mapping_refuses_a_mapping_that_is_already_gone(self) -> None:
        with self.assertRaisesRegex(ConfigError, "'app' is not mapped"):
            onboard.remove_mapping(self.conf, "app")
        self.assertEqual(self.backups(), [])

    def test_invalid_profile_name_is_refused(self) -> None:
        with self.assertRaises(ConfigError):
            onboard.add_mapping(self.conf, "bad name!", 2, "app")

    def test_profile_names_cannot_start_with_a_dash(self) -> None:
        for name in ("team-a", "1team", "a_b", "A9", "_team"):
            with self.subTest(name=name):
                self.assertIn(name, onboard.add_profile(self.conf, name, 2).profiles)
        onboard.add_mapping(self.conf, "_team", 2, "app")
        self.assertIn(
            '[profiles._team]\nreviews-per-hour = 2\nrepos = [\n  "app",\n]', self.conf.read_text(encoding="utf-8")
        )
        for name in ("-team", "-1", "--", "-h"):
            with self.subTest(name=name), self.assertRaisesRegex(ConfigError, "profile names cannot start with '-'"):
                onboard.add_mapping(self.conf, name, 2, "app")

    def test_add_profile_is_standalone_and_backed_up(self) -> None:
        result = onboard.add_profile(self.conf, "new_profile", 5)
        self.assertEqual(result.profiles["new_profile"].limit, 5)
        self.assertEqual(result.repos, {})
        [backup] = self.backups()
        self.assertEqual(backup.read_text(encoding="utf-8"), toml_settings(self.lines))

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
        source = self.root / "settings-alias.toml"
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
        backups = self.backups()
        real_parse = onboard.parse_config

        def reject_rendered(path: Path, *, text: str | None = None):
            if text and "[profiles.newer]" in text:
                self.assertEqual(self.conf.read_text(encoding="utf-8"), original)
                self.assertEqual(self.backups(), backups)
                raise ConfigError("bad rendered config")
            return real_parse(path, text=text)

        with mock.patch.object(onboard, "parse_config", side_effect=reject_rendered):
            with self.assertRaises(ConfigError):
                onboard.add_profile(self.conf, "newer", 2)
        self.assertEqual(self.conf.read_text(encoding="utf-8"), original)
        self.assertEqual(self.backups(), backups)

    def test_set_mapping_edits_only_matching_repo_and_accepts_spaces(self) -> None:
        spaced = self.root / "my app"
        (spaced / ".git").mkdir(parents=True)
        self.write(self.lines + "profile other 3\nrepo app team\nrepo my app team\n")
        result = onboard.set_mapping(self.conf, "my app", "other", "team")
        self.assertEqual(result.repos["my app"].profile, "other")
        self.assertEqual(
            self.conf.read_text(encoding="utf-8"),
            toml_settings(self.lines + "profile other 3\nrepo app team\nrepo my app other\n"),
        )

    def test_writes_sort_profiles_and_repositories_and_drop_comments(self) -> None:
        (self.root / "b-app" / ".git").mkdir(parents=True)
        self.conf.write_text(
            f"# a comment\nroot = {toml_path(self.root)}\n[profiles.zeta]\n"
            'reviews-per-hour = 2\nrepos = ["other", "app"]\n'
            "[profiles.Alpha]\nreviews-per-hour = 1\n",
            encoding="utf-8",
        )
        onboard.add_mapping(self.conf, "beta", 3, "b-app")
        text = self.conf.read_text(encoding="utf-8")
        self.assertNotIn("# a comment", text)
        self.assertLess(text.index("[profiles.Alpha]"), text.index("[profiles.beta]"))
        self.assertLess(text.index("[profiles.beta]"), text.index("[profiles.zeta]"))
        self.assertIn('repos = [\n  "app",\n  "other",\n]', text)
        self.assertIn("[profiles.Alpha]\nreviews-per-hour = 1\nrepos = []", text)

    def test_set_mapping_adds_unmapped_record_and_is_idempotent(self) -> None:
        changed = onboard.set_mapping(self.conf, "app", "team", None)
        self.assertEqual(changed.repos["app"].profile, "team")
        before = self.conf.read_text(encoding="utf-8")
        backups = self.backups()
        onboard.set_mapping(self.conf, "app", "team", "team")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), before)
        self.assertEqual(self.backups(), backups)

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
        real_write_backup = onboard._write_backup
        repointed = []

        def repoint_after_backup_is_staged(path: Path, text: str) -> Path:
            backup = real_write_backup(path, text)
            if not repointed:
                repointed.append(path)
                current.unlink()
                current.symlink_to(self.root / "other", target_is_directory=True)
            return backup

        with mock.patch.object(onboard, "_write_backup", side_effect=repoint_after_backup_is_staged):
            with self.assertRaisesRegex(ConfigError, "checkout changed"):
                onboard.set_mapping(self.conf, "current", "team", None, expected_checkout=expected)
        self.assertEqual(len(repointed), 1, "the symlink must be repointed during staging")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), before)
        self.assertEqual(self.backups(), [])

    @unittest.skipIf(os.name == "nt", "POSIX symlink replacement")
    def test_set_mapping_refuses_a_root_symlink_repointed_while_staging(self) -> None:
        for name in ("A", "B"):
            (self.base / name / "app" / ".git").mkdir(parents=True)
        current = self.base / "current"
        current.symlink_to(self.base / "A", target_is_directory=True)
        self.write(f"root {current}\nprofile team 2\n")
        expected = str((current / "app").resolve())
        before = self.conf.read_text(encoding="utf-8")
        real_write_backup = onboard._write_backup
        repointed = []

        def repoint_after_backup_is_staged(path: Path, text: str) -> Path:
            backup = real_write_backup(path, text)
            if not repointed:
                repointed.append(path)
                current.unlink()
                current.symlink_to(self.base / "B", target_is_directory=True)
            return backup

        with mock.patch.object(onboard, "_write_backup", side_effect=repoint_after_backup_is_staged):
            with self.assertRaisesRegex(ConfigError, "configured root changed"):
                onboard.set_mapping(self.conf, "app", "team", None, expected_checkout=expected)
        self.assertEqual(len(repointed), 1, "the root symlink must be repointed during staging")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), before)
        self.assertEqual(self.backups(), [])

    def test_set_mapping_rejects_a_changed_repository_key_under_a_new_root(self) -> None:
        new_root = self.root / "app"
        checkout = new_root / "nested"
        (checkout / ".git").mkdir(parents=True)
        self.write(f"root {new_root}\nprofile team 2\n")
        with self.assertRaisesRegex(ConfigError, "repository key changed"):
            onboard.set_mapping(
                self.conf,
                str(checkout),
                "team",
                None,
                expected_checkout=str(checkout.resolve()),
                expected_repository="app/nested",
            )

    @unittest.skipIf(os.name == "nt", "Windows disallows trailing spaces in names")
    def test_add_mapping_refuses_a_key_that_would_not_round_trip(self) -> None:
        (self.root / "~app " / ".git").mkdir(parents=True)
        before = self.conf.read_text(encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "cannot be stored in the settings file"):
            onboard.add_mapping(self.conf, "team", 2, "~app ")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), before)

    def test_add_mapping_round_trips_tilde_prefixed_and_internal_space_keys(self) -> None:
        (self.root / "~app" / ".git").mkdir(parents=True)
        (self.root / "my app" / ".git").mkdir(parents=True)
        self.assertIsNotNone(onboard.add_mapping(self.conf, "team", 2, "~app"))
        self.assertIsNotNone(onboard.add_mapping(self.conf, "team", 2, "my app"))
        config = parse_config(self.conf)
        self.assertEqual(config.repos["~app"].profile, "team")
        self.assertEqual(config.repos["my app"].profile, "team")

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
        conf = self.base / "profiles.conf"
        conf.write_text('root "work"\n', encoding="utf-8", newline="\n")
        self.assertEqual(parse_legacy_config(conf).root, literal.resolve())

    @unittest.skipIf(os.name == "nt", "Windows strips trailing spaces from directory names")
    def test_generated_root_round_trips_trailing_spaces(self) -> None:
        root = self.base / "work "
        root.mkdir()
        conf = self.base / "spaced-root.toml"
        onboard.ensure_config_root(conf, root)
        self.assertIn(f'root = "{root}"', conf.read_text(encoding="utf-8"))
        self.assertEqual(parse_config(conf).root, root.resolve())

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot contain quotes")
    def test_generated_root_escapes_quotes_and_backslashes(self) -> None:
        root = self.base / '"work\\trees'
        root.mkdir()
        conf = self.base / "quoted-root.toml"
        onboard.create_config(conf, root)
        self.assertIn('\\"work\\\\trees', conf.read_text(encoding="utf-8"))
        self.assertEqual(parse_config(conf).root, root.resolve())

    def test_ensure_config_root_round_trips_unicode_line_separators(self) -> None:
        root = self.base / "work\u2028folder"
        root.mkdir()
        conf = self.base / "unicode-line-root.toml"
        onboard.ensure_config_root(conf, root)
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
        with self.assertRaisesRegex(ConfigError, "cannot be stored"):
            onboard.set_mapping(self.conf, "C:app", "team", None)

    @unittest.skipIf(os.name == "nt", "Windows disallows these checkout names")
    def test_set_mapping_rejects_checkout_keys_that_change_when_serialized(self) -> None:
        for name in ("padded ", "projects\\app", "line\u2028break"):
            with self.subTest(name=name):
                (self.root / name / ".git").mkdir(parents=True)
                with self.assertRaisesRegex(ConfigError, "cannot be stored|without line breaks"):
                    onboard.set_mapping(self.conf, f"./{name}", "team", None)

    def test_set_mapping_refuses_a_config_changed_between_parse_and_rewrite(self) -> None:
        self.write(self.lines + "profile other 2\nrepo app team\n")
        changed = toml_settings(self.lines + "profile other 2\nrepo app other\n")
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

    def other(self) -> str:
        return toml_settings(self.lines + "profile other 2\n")

    def test_config_write_detects_manual_edit_after_the_backup_is_written(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        competing = original + "# manual edit\n"
        real_write_backup = onboard._write_backup

        def backup_then_edit(path: Path, text: str) -> Path:
            backup = real_write_backup(path, text)
            self.conf.write_text(competing, encoding="utf-8", newline="\n")
            return backup

        with mock.patch.object(onboard, "_write_backup", side_effect=backup_then_edit):
            with self.assertRaisesRegex(ConfigError, "configuration changed"):
                onboard._write_config(self.conf, original, self.other())
        self.assertEqual(self.conf.read_text(encoding="utf-8"), competing)
        self.assertEqual(self.backups(), [], "a backup of an unpublished save is removed")

    def test_config_write_refuses_a_profile_added_by_the_publish_validator(self) -> None:
        original = self.conf.read_text(encoding="utf-8")

        def append_profile_during_validation() -> None:
            with self.conf.open("a", encoding="utf-8") as handle:
                handle.write("\n[profiles.team-b]\nreviews-per-hour = 5\n")

        with self.assertRaisesRegex(ConfigError, "configuration changed"):
            onboard._write_config(self.conf, original, self.other(), before_publish=append_profile_during_validation)
        self.assertIn("[profiles.team-b]", self.conf.read_text(encoding="utf-8"))
        self.assertEqual(self.backups(), [])

    def test_every_save_keeps_a_new_private_timestamped_backup(self) -> None:
        first = self.conf.read_text(encoding="utf-8")
        _, backup_one = onboard._write_config(self.conf, first, self.other())
        second = self.conf.read_text(encoding="utf-8")
        _, backup_two = onboard._write_config(self.conf, second, toml_settings(self.lines + "profile another 2\n"))
        self.assertEqual(self.backups(), sorted([backup_one, backup_two]))
        self.assertEqual(backup_one.read_text(encoding="utf-8"), first)
        self.assertEqual(backup_two.read_text(encoding="utf-8"), second)
        if os.name == "posix":
            self.assertEqual((self.base / "backups").stat().st_mode & 0o777, 0o700)
            self.assertEqual(backup_one.stat().st_mode & 0o777, 0o600)

    def test_backups_made_in_the_same_second_get_distinct_names(self) -> None:
        moment = onboard.datetime(2026, 12, 22, 9, 30, 15, tzinfo=onboard.UTC)
        with mock.patch.object(onboard, "datetime", wraps=onboard.datetime) as clock:
            clock.now.return_value = moment
            names = [onboard._write_backup(self.conf, f"version {n}\n").name for n in range(3)]
        self.assertEqual(
            names,
            ["config.20261222T093015Z.toml", "config.20261222T093015Z-2.toml", "config.20261222T093015Z-3.toml"],
        )

    @unittest.skipIf(os.name == "nt", "Windows has no POSIX permission bits")
    def test_an_existing_backup_folder_keeps_its_permissions(self) -> None:
        folder = self.base / "backups"
        folder.mkdir()
        folder.chmod(0o775)
        backup = onboard._write_backup(self.conf, "text\n")
        self.assertEqual(folder.stat().st_mode & 0o777, 0o775)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)

    def test_backup_folder_permissions_are_left_to_windows(self) -> None:
        fake_os = SimpleNamespace(**{**vars(os), "name": "nt"})
        with (
            mock.patch.object(onboard, "os", fake_os),
            mock.patch.object(onboard, "restrict") as restrict,
        ):
            backup = onboard._write_backup(self.conf, "text\n")
        restrict.assert_not_called()
        self.assertEqual(backup.read_text(encoding="utf-8"), "text\n")

    def test_config_write_keeps_the_backup_when_the_result_cannot_be_read(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        real_replace = onboard.os.replace
        real_read = onboard._read_config_text
        attempted = False

        def fail_config_publish(source: Path, destination: Path) -> None:
            nonlocal attempted
            if destination == self.conf:
                attempted = True
                raise OSError("replacement result unknown")
            real_replace(source, destination)

        def unreadable_after_attempt(path: Path) -> str:
            if attempted:
                raise OSError("settings cannot be read")
            return real_read(path)

        with (
            mock.patch.object(onboard.os, "replace", side_effect=fail_config_publish),
            mock.patch.object(onboard, "_read_config_text", side_effect=unreadable_after_attempt),
            self.assertRaisesRegex(OSError, "replacement result unknown"),
        ):
            onboard._write_config(self.conf, original, self.other())
        [backup] = self.backups()
        self.assertEqual(backup.read_text(encoding="utf-8"), original)

    def test_an_incomplete_backup_is_removed_and_nothing_is_published(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        real_fdopen = os.fdopen

        def full_disk(fd: int, *args, **kwargs):
            handle = real_fdopen(fd, *args, **kwargs)
            wrapper = mock.MagicMock()
            wrapper.__enter__.return_value.write.side_effect = OSError("disk full")
            wrapper.__exit__.side_effect = lambda *_: handle.close()
            return wrapper

        with (
            mock.patch.object(onboard.os, "fdopen", side_effect=full_disk),
            self.assertRaisesRegex(OSError, "disk full"),
        ):
            onboard._write_config(self.conf, original, self.other())
        self.assertEqual(self.backups(), [])
        self.assertEqual(self.conf.read_text(encoding="utf-8"), original)

    def test_backup_gives_up_after_too_many_saves_in_one_second(self) -> None:
        with (
            mock.patch.object(onboard, "_publish_new", side_effect=FileExistsError),
            self.assertRaisesRegex(ConfigError, "Too many settings backups"),
        ):
            onboard._write_backup(self.conf, "text\n")

    def test_config_write_does_not_publish_when_the_backup_folder_cannot_be_made(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        (self.base / "backups").write_text("not a folder\n", encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "backups is not a folder. Move it away"):
            onboard._write_config(self.conf, original, self.other())
        self.assertEqual(self.conf.read_text(encoding="utf-8"), original)

    def test_config_write_removes_its_backup_when_publication_fails(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        real_replace = onboard.os.replace

        def fail_config_publish(source: Path, destination: Path) -> None:
            if destination == self.conf:
                raise OSError("config replacement failed")
            real_replace(source, destination)

        with mock.patch.object(onboard.os, "replace", side_effect=fail_config_publish):
            with self.assertRaisesRegex(OSError, "config replacement failed"):
                onboard._write_config(self.conf, original, self.other())
        self.assertEqual(self.conf.read_text(encoding="utf-8"), original)
        self.assertEqual(self.backups(), [])

    def test_config_write_keeps_the_interrupt_when_its_backup_cannot_be_removed(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        real_write = onboard._write_atomic
        real_unlink = Path.unlink

        def interrupt_before_publication(path: Path, text: str, **kwargs) -> None:
            if path == self.conf:
                raise KeyboardInterrupt
            real_write(path, text, **kwargs)

        def fail_backup_unlink(path: Path, *args, **kwargs) -> None:
            if path.parent == self.base / "backups" and path.suffix != ".tmp":
                raise OSError("backup removal failed")
            real_unlink(path, *args, **kwargs)

        with (
            mock.patch.object(onboard, "_write_atomic", side_effect=interrupt_before_publication),
            mock.patch.object(Path, "unlink", fail_backup_unlink),
            self.assertRaises(KeyboardInterrupt),
        ):
            onboard._write_config(self.conf, original, self.other())
        self.assertEqual(self.conf.read_text(encoding="utf-8"), original)
        [backup] = self.backups()
        self.assertEqual(backup.read_text(encoding="utf-8"), original)

    def test_config_write_keeps_the_backup_when_publication_may_have_happened(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        updated = self.other()
        real_replace = onboard.os.replace

        def publish_then_fail(source: Path, destination: Path) -> None:
            real_replace(source, destination)
            if destination == self.conf:
                raise OSError("replacement result unknown")

        with mock.patch.object(onboard.os, "replace", side_effect=publish_then_fail):
            with self.assertRaisesRegex(OSError, "replacement result unknown"):
                onboard._write_config(self.conf, original, updated)
        self.assertEqual(self.conf.read_text(encoding="utf-8"), updated)
        [backup] = self.backups()
        self.assertEqual(backup.read_text(encoding="utf-8"), original)

    def test_config_write_keeps_the_backup_if_publication_then_interrupts(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        updated = self.other()
        real_write = onboard._write_atomic

        def publish_then_interrupt(path: Path, text: str, **kwargs) -> None:
            real_write(path, text, **kwargs)
            if path == self.conf:
                raise KeyboardInterrupt

        with mock.patch.object(onboard, "_write_atomic", side_effect=publish_then_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                onboard._write_config(self.conf, original, updated)
        self.assertEqual(self.conf.read_text(encoding="utf-8"), updated)
        [backup] = self.backups()
        self.assertEqual(backup.read_text(encoding="utf-8"), original)

    def test_config_write_race_detection_is_best_effort_for_manual_edit_after_check(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        updated = self.other()
        competing = original + "# manual edit in the check-to-replace window\n"
        real_replace = onboard.os.replace

        def edit_after_check(source: Path, destination: Path) -> None:
            if destination == self.conf:
                self.conf.write_text(competing, encoding="utf-8", newline="\n")
            real_replace(source, destination)

        with mock.patch.object(onboard.os, "replace", side_effect=edit_after_check):
            result, _ = onboard._write_config(self.conf, original, updated)

        self.assertIn("other", result.profiles)
        # Manual editors do not coordinate with Fluffle's lock; a write after the content check
        # can be replaced. The check detects observed changes, but cannot guarantee preservation.
        self.assertEqual(self.conf.read_text(encoding="utf-8"), updated)

    def test_config_validation_failure_preserves_a_newer_manual_edit(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        competing = original + "# editor version\n"

        def editor_write_then_fail(_path: Path, *, text: str) -> None:
            self.conf.write_text(competing, encoding="utf-8", newline="\n")
            raise ConfigError("invalid generated version")

        with mock.patch.object(onboard, "parse_config", side_effect=editor_write_then_fail):
            with self.assertRaisesRegex(ConfigError, "invalid generated version"):
                onboard._write_config(self.conf, original, original + "unknown = 1\n")
        self.assertEqual(self.conf.read_text(encoding="utf-8"), competing)
        self.assertEqual(self.backups(), [])

    def test_config_write_preserves_an_edit_after_validation(self) -> None:
        original = self.conf.read_text(encoding="utf-8")
        competing = original + "# editor version\n"

        def validate_then_edit(_path: Path, *, text: str):
            config = parse_config(self.conf, text=text)
            self.conf.write_text(competing, encoding="utf-8", newline="\n")
            return config

        with mock.patch.object(onboard, "parse_config", side_effect=validate_then_edit):
            with self.assertRaisesRegex(ConfigError, "configuration changed"):
                onboard._write_config(self.conf, original, self.other())
        self.assertEqual(self.conf.read_text(encoding="utf-8"), competing)
        self.assertEqual(self.backups(), [])

    def test_convert_legacy_writes_toml_and_keeps_the_old_file(self) -> None:
        legacy = self.base / "profiles.conf"
        legacy_text = f"# old\nroot {self.root}\nprofile team 2\nprofile other 3\nrepo app other\nrepo ./other team\n"
        legacy.write_text(legacy_text, encoding="utf-8")
        target = self.base / "converted" / "config.toml"
        target.parent.mkdir()
        config, backup = onboard.convert_legacy(legacy, target)
        self.assertEqual(parse_config(target), config)
        self.assertEqual({rel: m.profile for rel, m in config.repos.items()}, {"app": "other", "other": "team"})
        self.assertEqual(legacy.read_text(encoding="utf-8"), legacy_text, "the old file stays for older builds")
        self.assertEqual(backup.parent, self.base / "backups")
        self.assertRegex(backup.name, r"^profiles\.\d{8}T\d{6}Z\.conf$")
        self.assertEqual(backup.read_text(encoding="utf-8"), legacy_text)
        with self.assertRaisesRegex(ConfigError, "already exists; nothing was converted"):
            onboard.convert_legacy(legacy, target)

    def test_a_conversion_with_a_missing_root_points_to_the_old_file(self) -> None:
        home = self.base.resolve() / "old-home"
        home.mkdir()
        legacy = home / "profiles.conf"
        legacy.write_text("root gone\n", encoding="utf-8")
        with self.assertRaises(ConfigError) as caught:
            onboard.convert_legacy(legacy, home / "config.toml")
        self.assertIn(f"change root in {legacy} and run setup again", str(caught.exception))
        self.assertNotIn("root set", str(caught.exception))
        self.assertFalse((home / "config.toml").exists())

    @unittest.skipIf(os.name == "nt", "creating symlinks on Windows needs extra rights")
    def test_convert_legacy_keeps_relative_folders_of_a_symlinked_file(self) -> None:
        shared = self.base / "shared"
        (shared / "code").mkdir(parents=True)
        home = self.base / "settings"
        home.mkdir()
        (shared / "profiles.conf").write_text("root code\nstate state\nprofile team 2\n", encoding="utf-8")
        legacy = home / "profiles.conf"
        legacy.symlink_to(shared / "profiles.conf")
        before = parse_legacy_config(legacy)
        config, _ = onboard.convert_legacy(legacy, home / "config.toml")
        self.assertEqual((config.root, config.state_dir), (before.root, before.state_dir))
        self.assertEqual(config.root, (shared / "code").resolve())

    @unittest.skipIf(os.name == "nt", "creating symlinks on Windows needs extra rights")
    def test_convert_legacy_reads_text_and_folders_from_one_file_when_a_symlink_moves(self) -> None:
        for name in ("one", "two"):
            (self.base / name / "code").mkdir(parents=True)
            (self.base / name / "profiles.conf").write_text(f"root code\nprofile {name} 2\n", encoding="utf-8")
        home = self.base / "settings"
        home.mkdir()
        legacy = home / "profiles.conf"
        legacy.symlink_to(self.base / "one" / "profiles.conf")
        real_document = onboard.legacy_document

        def retarget_after_read(text: str) -> dict:
            legacy.unlink()
            legacy.symlink_to(self.base / "two" / "profiles.conf")
            return real_document(text)

        with mock.patch.object(onboard, "legacy_document", side_effect=retarget_after_read):
            config, _ = onboard.convert_legacy(legacy, home / "config.toml")
        self.assertEqual(list(config.profiles), ["one"])
        self.assertEqual(config.root, (self.base / "one" / "code").resolve())

    def test_convert_legacy_keeps_relative_and_home_folders_as_written(self) -> None:
        legacy = self.base / "profiles.conf"
        name = self.root.relative_to(self.base).as_posix()
        legacy.write_text(f"root {name}\nstate ~/fluffle-state\n", encoding="utf-8")
        target = self.base / "config-new.toml"
        onboard.convert_legacy(legacy, target)
        text = target.read_text(encoding="utf-8")
        self.assertIn(f'root = "{name}"', text)
        self.assertIn('state = "~/fluffle-state"', text)
        elsewhere = self.base / "elsewhere"
        elsewhere.mkdir()
        onboard.convert_legacy(legacy, elsewhere / "config.toml")
        self.assertIn('state = "~/fluffle-state"', (elsewhere / "config.toml").read_text(encoding="utf-8"))

    def test_convert_legacy_backs_up_the_exact_bytes(self) -> None:
        legacy = self.base / "profiles.conf"
        content = f"root {self.root}\r\nprofile team 2\r\n".encode()
        legacy.write_bytes(content)
        _, backup = onboard.convert_legacy(legacy, self.base / "config-new.toml")
        self.assertEqual(backup.read_bytes(), content)

    def test_convert_legacy_refuses_unreadable_or_invalid_old_settings(self) -> None:
        target = self.base / "config-new.toml"
        with self.assertRaisesRegex(ConfigError, "cannot read"):
            onboard.convert_legacy(self.base / "missing.conf", target)
        legacy = self.base / "profiles.conf"
        legacy.write_text(f"root {self.root}\nrepo app nobody\n", encoding="utf-8")
        with self.assertRaisesRegex(ConfigError, "line 2: repo maps to undefined profile"):
            onboard.convert_legacy(legacy, target)
        self.assertFalse(target.exists())
        self.assertEqual(self.backups(), [])

    def test_a_backup_gets_its_name_only_when_it_is_complete(self) -> None:
        seen = []
        real_publish = onboard._publish_new

        def record(staged: Path, path: Path) -> None:
            seen.append((staged.read_text(encoding="utf-8"), path.exists()))
            real_publish(staged, path)

        with mock.patch.object(onboard, "_publish_new", side_effect=record):
            backup = onboard._write_backup(self.conf, "text\n")
        self.assertEqual(seen, [("text\n", False)])
        self.assertEqual(list(backup.parent.iterdir()), [backup])

    def limited_filesystem(self) -> contextlib.AbstractContextManager:
        """A filesystem with neither hard links nor a rename that refuses to replace."""
        stack = contextlib.ExitStack()
        invalid = OSError(errno.EINVAL, "Invalid argument")
        stack.enter_context(mock.patch.object(onboard.os, "link", side_effect=invalid))
        stack.enter_context(mock.patch.object(onboard, "_rename_no_replace", side_effect=invalid))
        return stack

    @unittest.skipIf(os.name == "nt", "Windows provides no-replace semantics through os.rename")
    def test_first_run_fails_without_publishing_when_no_no_replace_primitive_exists(self) -> None:
        import ctypes

        missing = self.base / "first-run-no-primitive.toml"
        with (
            mock.patch.object(onboard.os, "link", side_effect=OSError("hard links unavailable")),
            mock.patch.object(onboard.sys, "platform", "unsupported"),
            mock.patch.object(ctypes, "CDLL", return_value=object()),
            self.assertRaisesRegex(ConfigError, "no-replace publication.*on another disk"),
        ):
            onboard.ensure_config_root(missing, self.root)
        self.assertFalse(missing.exists())

    def test_saves_work_on_a_limited_filesystem_but_conversion_refuses(self) -> None:
        legacy = self.base / "profiles.conf"
        legacy.write_text(f"root {self.root}\nprofile team 2\n", encoding="utf-8")
        moment = onboard.datetime(2026, 12, 22, 9, 30, 15, tzinfo=onboard.UTC)
        with (
            self.limited_filesystem(),
            mock.patch.object(onboard, "datetime", wraps=onboard.datetime) as clock,
        ):
            clock.now.return_value = moment
            backups = [onboard._write_backup(self.conf, f"version {n}\n") for n in range(2)]
            onboard.add_profile(self.conf, "another", 2)
            with self.assertRaisesRegex(ConfigError, "without a risk of replacing another file"):
                onboard.convert_legacy(legacy, self.base / "config-new.toml")
        self.assertEqual([path.read_text(encoding="utf-8") for path in backups], ["version 0\n", "version 1\n"])
        self.assertIn("another", parse_config(self.conf).profiles)
        self.assertEqual(len(list(backups[0].parent.iterdir())), 3, "two copies and the save; none from the refusal")
        self.assertFalse((self.base / "config-new.toml").exists())

    def test_convert_legacy_refuses_when_an_unlocked_old_file_changes(self) -> None:
        legacy = self.base / "profiles.conf"
        legacy.write_text(f"root {self.root}\nprofile team 2\n", encoding="utf-8")
        target = self.base / "config-new.toml"
        real_backup = onboard._write_backup

        def another_account_saves(path: Path, text: str) -> Path:
            with legacy.open("a", encoding="utf-8") as handle:
                handle.write("profile late 1\n")
            return real_backup(path, text)

        with (
            mock.patch.object(onboard.os, "access", return_value=False),
            mock.patch.object(onboard, "_write_backup", side_effect=another_account_saves),
            self.assertRaisesRegex(ConfigError, "changed during the conversion. Run the command again"),
        ):
            onboard.convert_legacy(legacy, target)
        self.assertFalse(target.exists())
        self.assertEqual(self.backups(), [])

    def test_a_failed_save_on_a_limited_filesystem_leaves_nothing_behind(self) -> None:
        with (
            self.limited_filesystem(),
            mock.patch.object(onboard.os, "replace", side_effect=OSError("disk full")),
            self.assertRaisesRegex(OSError, "disk full"),
        ):
            onboard._write_backup(self.conf, "text\n")
        self.assertEqual(list((self.base / "backups").iterdir()), [])

    def test_convert_legacy_removes_its_backup_when_another_program_creates_the_settings_first(self) -> None:
        legacy = self.base / "profiles.conf"
        legacy.write_text(f"root {self.root}\nprofile team 2\n", encoding="utf-8")
        target = self.base / "config-new.toml"
        real_backup = onboard._write_backup

        def created_meanwhile(path: Path, text: str) -> Path:
            target.write_text("# someone else's file\n", encoding="utf-8")
            return real_backup(path, text)

        with (
            mock.patch.object(onboard, "_write_backup", side_effect=created_meanwhile),
            self.assertRaisesRegex(ConfigError, "was created while saving"),
        ):
            onboard.convert_legacy(legacy, target)
        self.assertEqual(target.read_text(encoding="utf-8"), "# someone else's file\n")
        self.assertEqual(self.backups(), [])

    def test_convert_legacy_includes_a_change_an_older_build_saves_first(self) -> None:
        legacy = self.base / "profiles.conf"
        legacy.write_text(f"root {self.root}\nprofile team 2\n", encoding="utf-8")
        real_lock = onboard.file_lock

        @contextlib.contextmanager
        def older_build_saves_before_we_get_the_lock(path: Path):
            if path == legacy.resolve().with_name("profiles.conf.lock"):
                with legacy.open("a", encoding="utf-8") as handle:
                    handle.write("profile late 1\n")
            with real_lock(path):
                yield

        with mock.patch.object(onboard, "file_lock", older_build_saves_before_we_get_the_lock):
            config, _ = onboard.convert_legacy(legacy, self.base / "config-new.toml")
        self.assertEqual(set(config.profiles), {"team", "late"})

    def test_convert_legacy_works_when_the_old_folder_is_read_only(self) -> None:
        legacy = self.base / "profiles.conf"
        legacy.write_text(f"root {self.root}\nprofile team 2\n", encoding="utf-8")
        with mock.patch.object(onboard.os, "access", return_value=False):
            config, _ = onboard.convert_legacy(legacy, self.base / "config-new.toml")
        self.assertEqual(set(config.profiles), {"team"})
        self.assertFalse((self.base / "profiles.conf.lock").exists())

    def test_convert_legacy_keeps_its_backup_when_interrupted_after_publication(self) -> None:
        legacy = self.base / "profiles.conf"
        legacy.write_text(f"root {self.root}\nprofile team 2\n", encoding="utf-8")
        target = self.base / "config-new.toml"
        real_write = onboard._write_atomic

        def interrupted(*args, **kwargs) -> None:
            real_write(*args, **kwargs)
            raise KeyboardInterrupt

        with mock.patch.object(onboard, "_write_atomic", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            onboard.convert_legacy(legacy, target)
        self.assertTrue(target.exists())
        self.assertEqual(len(self.backups()), 1)

    def test_convert_legacy_reports_an_old_file_that_links_to_itself(self) -> None:
        with (
            mock.patch.object(onboard, "resolve_path", side_effect=RuntimeError("Symlink loop")),
            self.assertRaisesRegex(ConfigError, "cannot read .*Symlink loop"),
        ):
            onboard.convert_legacy(self.base / "profiles.conf", self.base / "config-new.toml")

    def test_convert_legacy_removes_its_backup_when_publication_fails(self) -> None:
        legacy = self.base / "profiles.conf"
        legacy.write_text(f"root {self.root}\nprofile team 2\n", encoding="utf-8")
        target = self.base / "config-new.toml"
        with (
            mock.patch.object(onboard, "_write_atomic", side_effect=OSError("disk full")),
            self.assertRaisesRegex(OSError, "disk full"),
        ):
            onboard.convert_legacy(legacy, target)
        self.assertFalse(target.exists())
        self.assertEqual(self.backups(), [])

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
            f'root = {toml_path(self.root)}\n[profiles.team]\nreviews-per-hour = 2\nrepos = ["app/."]\n'
            "[profiles.other]\nreviews-per-hour = 2\n",
            encoding="utf-8",
        )
        result = onboard.set_mapping(self.conf, "app", "other", "team")
        self.assertEqual(result.repos, {"app": result.repos["app"]})
        self.assertNotIn("app/.", self.conf.read_text(encoding="utf-8"))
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
            if text is not None and '[profiles.team]\nreviews-per-hour = 2\nrepos = [\n  "app"' in text:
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
        fresh = self.base / "new" / "config.toml"
        onboard.create_config(fresh, self.root)
        self.assertEqual(parse_config(fresh).root, self.root.resolve())

    @unittest.skipUnless(os.name == "posix", "POSIX directory permissions")
    def test_private_user_config_directory_is_owner_only(self) -> None:
        folder = self.base / ".fluffle"
        config = folder / "config.toml"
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
        self.conf = self.base / "config.toml"
        self.lines = f"root {self.root}\nprofile alice 3\n"
        self.conf.write_text(toml_settings(self.lines), encoding="utf-8", newline="\n")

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
            rc, output = self.run_add("--yes")
        self.assertEqual(rc, 0)
        config = parse_config(self.conf)
        self.assertEqual(config.repos["app"].profile, "alice")
        self.assertIn("GitHub owner 'alice' is your GitHub account", output)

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
        self.assertEqual(parse_config(self.conf).repos, {})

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
        self.conf.write_text(toml_settings(self.lines + "profile free-account 4\n"), encoding="utf-8")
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
        self.assertEqual(parse_config(self.conf).repos, {})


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
            conf = base / "config.toml"
            conf.write_text(
                toml_settings(f"root {base / 'code'}\nstate state-dir\ncontext colima-x\nprofile p 3\n"),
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
            conf = base / "config.toml"
            conf.write_text(toml_settings(f"root {base / 'code'}\n"), encoding="utf-8", newline="\n")
            config = parse_config(conf)
            self.assertIsNone(config.state_dir)
            self.assertIsNone(config.docker_context)

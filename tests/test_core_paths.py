"""Edge and error paths in review, state, config and onboarding, without Docker or GitHub."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import shutil
import socket
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fluffle import docker, onboard, review, state
from fluffle.config import (
    DEFAULT_RUNNER_LIMITS,
    ConfigError,
    RunnerLimits,
    _refuse_escapes,
    _shell_quote,
    contained_path,
    legacy_document,
    load_document,
    parse_config,
    parse_legacy_config,
)
from fluffle.state import State, file_lock, parse_utc_iso, pid_alive, utc_iso
from tests.support import Workspace, toml_path, toml_settings


class ConfigErrorTests(unittest.TestCase):
    """Every malformed setting is refused: config.toml by setting name, old profiles.conf lines by line number."""

    def check(self, text: str, message: str) -> None:
        """An old-format record, read by the converter, is refused with its line number."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "code").mkdir()
            conf = base / "profiles.conf"
            conf.write_text(f"root {base / 'code'}\n" + text, encoding="utf-8")
            with self.assertRaises(ConfigError) as ctx:
                parse_legacy_config(conf)
        self.assertIn(message, str(ctx.exception))

    def check_toml(self, text: str, message: str, *, root: bool = True) -> None:
        """A config.toml setting is refused with a message that names it."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "code").mkdir()
            conf = base / "config.toml"
            # Written as root="..." so the file never looks like an old-format root record.
            head = f"root={toml_path(base / 'code')}\n" if root else ""
            conf.write_text(head + text, encoding="utf-8")
            with self.assertRaises(ConfigError) as ctx:
                parse_config(conf)
        self.assertIn(message, str(ctx.exception))

    def test_each_malformed_record_is_refused(self) -> None:
        cases = {
            "root again\n": "root is declared more than once",
            "state a\nstate b\n": "state is declared more than once",
            "state\n": "state needs a directory",
            "context a\ncontext b\n": "context is declared more than once",
            "context two words\n": "expected 'context",
            "context\n": "expected 'context",
            "profile only-name\n": "expected 'profile",
            "profile bad!name 3\n": "invalid profile name",
            "profile dup 3\nprofile dup 4\n": "duplicate profile",
            "profile TeamA 3\nprofile teama 4\n": "profile 'teama' differs from 'TeamA' only by case",
            "profile evidence 3\n": "profile name 'evidence' is reserved for Fluffle state",
            "profile EVIDENCE 3\n": "profile name 'EVIDENCE' is reserved for Fluffle state",
            "profile p zero\n": "reviews-per-hour must be a positive integer",
            "profile p 0\n": "reviews-per-hour must be a positive integer",
            "profile p 3\nrepo projects/a\n": "expected 'repo",
            "profile p 3\nrepo ../escape p\n": "unsafe repository path",
            "profile p 3\nrepo /abs p\n": "must be relative to root",
            "profile p 3\nrepo projects/a p\nrepo projects/a p\n": "duplicate repository mapping",
            "profile p 3\nrepo projects/a missing\n": "undefined profile",
            "bogus line\n": "unknown record",
            "runner-limits memory=4g\nrunner-limits cpus=2\n": "line 3: runner-limits is declared more than once",
            "runner-limits\n": "line 2: expected 'runner-limits memory=<size>",
            "runner-limits memory\n": "unknown runner limit 'memory'",
            "runner-limits swap=1g\n": "unknown runner limit 'swap=1g'",
            "runner-limits memory=4g memory=2g\n": "runner limit 'memory' is set more than once",
            "runner-limits memory=4\n": "runner memory must be a whole number of megabytes or gigabytes",
            "runner-limits memory=1.5g\n": "got '1.5g'",
            "runner-limits memory=5m\n": "at least 6m",
            "runner-limits memory=0g\n": "runner memory must be",
            "runner-limits cpus=0\n": "runner cpus must be a number of CPUs from 0.01",
            "runner-limits cpus=0.001\n": "got '0.001'",
            "runner-limits cpus=-1\n": "runner cpus must be",
            "runner-limits cpus=two\n": "runner cpus must be",
            "runner-limits pids=0\n": "runner pids must be a positive whole number",
            "runner-limits pids=-1\n": "runner pids must be",
            "runner-limits pids=1.5\n": "runner pids must be",
        }
        for text, message in cases.items():
            with self.subTest(text=text):
                self.check(text, message)

    def test_each_malformed_setting_is_refused(self) -> None:
        cases = {
            'root = "again"\n': "not valid TOML",
            'state = "a"\nstate = "b"\n': "not valid TOML",
            'state = ""\n': "state must be a non-empty text value in quotes",
            "state = 3\n": "state must be a non-empty text value in quotes",
            'context = "two words"\n': "context must be one Docker context name",
            'context = ""\n': "context must be a non-empty text value",
            "bogus = 1\n": "unknown setting 'bogus'. Settings are: root, state, context, runner-limits, profiles",
            "profiles = 3\n": "profiles must be tables such as [profiles.team-a]",
            "[profiles]\np = 3\n": "profile 'p' must be a table: [profiles.p]",
            '[profiles."bad!name"]\nreviews-per-hour = 3\n': "invalid profile name 'bad!name'",
            "[profiles.dup]\nreviews-per-hour = 3\n[profiles.dup]\nreviews-per-hour = 4\n": "not valid TOML",
            "[profiles.TeamA]\nreviews-per-hour = 3\n[profiles.teama]\nreviews-per-hour = 4\n": (
                "profile 'teama' differs from 'TeamA' only by case; rename one of them in the settings file"
            ),
            "[profiles.evidence]\nreviews-per-hour = 3\n": "profile name 'evidence' is reserved for Fluffle state",
            "[profiles.EVIDENCE]\nreviews-per-hour = 3\n": "profile name 'EVIDENCE' is reserved for Fluffle state",
            "[profiles.-team]\nreviews-per-hour = 3\n": (
                "profile '-team' cannot start with '-'; rename it in the settings file"
            ),
            "[profiles.p]\nrepos = []\n": "profile 'p': reviews-per-hour must be a positive whole number",
            "[profiles.p]\nreviews-per-hour = 0\n": "profile 'p': reviews-per-hour must be a positive whole number",
            '[profiles.p]\nreviews-per-hour = "3"\n': "reviews-per-hour must be a positive whole number",
            "[profiles.p]\nreviews-per-hour = 1.5\n": "reviews-per-hour must be a positive whole number",
            "[profiles.p]\nreviews-per-hour = true\n": "reviews-per-hour must be a positive whole number",
            "[profiles.p]\nreviews-per-hour = 3\nlimit = 4\n": (
                "profile 'p': unknown setting 'limit'. Settings are: reviews-per-hour, repos"
            ),
            '[profiles.p]\nreviews-per-hour = 3\nrepos = "projects/a"\n': "profile 'p': repos must be a list of paths",
            "[profiles.p]\nreviews-per-hour = 3\nrepos = [3]\n": "profile 'p': repos must be a list of paths",
            '[profiles.p]\nreviews-per-hour = 3\nrepos = ["../escape"]\n': "unsafe repository path: ../escape",
            '[profiles.p]\nreviews-per-hour = 3\nrepos = ["/abs"]\n': "must be relative to root: /abs",
            '[profiles.p]\nreviews-per-hour = 3\nrepos = [""]\n': "must be relative to root",
            '[profiles.p]\nreviews-per-hour = 3\nrepos = ["projects/a", "projects/a"]\n': (
                "repository 'projects/a' is listed twice under 'p'; keep one"
            ),
            '[profiles.p]\nreviews-per-hour = 3\nrepos = ["projects/a"]\n'
            '[profiles.q]\nreviews-per-hour = 3\nrepos = ["projects/./a"]\n': (
                "repository 'projects/a' is listed under both 'p' and 'q'; keep one"
            ),
            '"runner-limits" = 3\n': "runner-limits must be a table: [runner-limits]",
            '[runner-limits]\nswap = "1g"\n': "unknown runner limit 'swap'. Limits are: memory, cpus, pids",
            "[runner-limits]\nmemory = true\n": 'runner-limits: memory must be a value such as "4g", 2 or 1024',
            "[runner-limits]\ncpus = [2]\n": "runner-limits: cpus must be a value such as",
            "[runner-limits]\nmemory = 4\n": "runner memory must be a whole number of megabytes or gigabytes",
            '[runner-limits]\nmemory = "1.5g"\n': "got '1.5g'",
            '[runner-limits]\nmemory = "5m"\n': "at least 6m",
            "[runner-limits]\ncpus = 0\n": "runner cpus must be a number of CPUs from 0.01",
            "[runner-limits]\ncpus = 0.001\n": "got '0.001'",
            "[runner-limits]\ncpus = -1\n": "runner cpus must be",
            '[runner-limits]\ncpus = "two"\n': "runner cpus must be",
            "[runner-limits]\npids = 0\n": "runner pids must be a positive whole number",
            "[runner-limits]\npids = 1.5\n": "runner pids must be",
        }
        for text, message in cases.items():
            with self.subTest(text=text):
                self.check_toml(text, message)

    def test_root_must_be_present_and_a_non_empty_path_in_quotes(self) -> None:
        cases = {
            "[profiles.p]\nreviews-per-hour = 3\n": 'missing root: add a line such as root = "/path/to/your/code"',
            "root = 3\n": "root must be a non-empty text value in quotes",
            'root = ""\n': "root must be a non-empty text value in quotes",
            'root = "bad\\u0000root"\n': "root must be a valid path",
        }
        for text, message in cases.items():
            with self.subTest(text=text):
                self.check_toml(text, message, root=False)

    def test_settings_that_are_not_toml_are_refused(self) -> None:
        self.check_toml("this is not toml\n", "the settings file is not valid TOML", root=False)

    def test_old_format_text_in_config_toml_is_refused_with_the_way_to_convert_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            conf = base / "config.toml"
            conf.write_text("# old file\n\nroot code\nprofile p 3\n", encoding="utf-8")
            with self.assertRaises(ConfigError) as ctx:
                parse_config(conf)
            message = str(ctx.exception)
            self.assertIn("uses the old profiles.conf format", message)
            self.assertIn("Name it profiles.conf, then run `fluffle --config <its folder>/config.toml setup`", message)
            with self.assertRaisesRegex(ConfigError, "These settings use the old profiles.conf format"):
                load_document("root code\n")
            legacy = base / "profiles.conf"
            with self.assertRaises(ConfigError) as ctx:
                parse_config(legacy, text="root code\n")
            target = base.absolute() / "config.toml"
            self.assertIn(f"Point --config or FLUFFLE_CONFIG at {target} instead.", str(ctx.exception))
            conf.unlink()
            with self.assertRaises(ConfigError) as ctx:
                parse_config(legacy, text="root code\n")
            self.assertIn(
                f"Convert it with `fluffle --config {_shell_quote(str(target))} setup`, "
                f"then point --config or FLUFFLE_CONFIG at {target}.",
                str(ctx.exception),
            )

    @unittest.skipIf(os.name == "nt", "creating symlinks on Windows needs extra rights")
    def test_conversion_advice_names_the_selected_path_of_a_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "custom.conf").write_text("root code\n", encoding="utf-8")
            legacy = base / "profiles.conf"
            legacy.symlink_to(base / "custom.conf")
            with self.assertRaisesRegex(ConfigError, "Convert it with") as ctx:
                parse_config(legacy)
            self.assertIn(f"{legacy.absolute()} uses the old profiles.conf format", str(ctx.exception))

    def test_a_missing_config_toml_next_to_an_old_profiles_conf_asks_for_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "profiles.conf").write_text("root code\n", encoding="utf-8")
            conf = base / "config.toml"
            with self.assertRaises(ConfigError) as ctx:
                parse_config(conf)
            message = str(ctx.exception)
            self.assertIn("Fluffle now keeps settings in config.toml", message)
            self.assertIn(f"Run `fluffle --config {_shell_quote(str(conf.absolute()))} setup` to convert it", message)
            self.assertTrue((base / "profiles.conf").exists())

    def test_a_windows_path_in_double_quotes_gets_a_hint(self) -> None:
        self.check_toml('root = "C:\\Users\\you\\code"\n', "write a Windows path in single quotes", root=False)
        self.check_toml('root = "C:\\temp\\new"\n', "write a Windows path in single quotes", root=False)

    def test_a_root_that_windows_calls_invalid_gets_the_same_hint(self) -> None:
        real_stat = Path.stat

        def windows_stat(path: Path, **kwargs):
            if "\t" in str(path):
                raise OSError(errno.EINVAL, "The filename, directory name, or volume label syntax is incorrect")
            return real_stat(path, **kwargs)

        with mock.patch.object(Path, "stat", windows_stat):
            self.check_toml('root = "C:\\temp\\new"\n', "write a Windows path in single quotes", root=False)

    def test_control_characters_in_names_are_refused_only_on_windows(self) -> None:
        with self.assertRaisesRegex(ConfigError, "state contains a control character.*single quotes"):
            _refuse_escapes("D:\temp", "state", windows=True)
        _refuse_escapes("D:\\temp", "state", windows=True)
        _refuse_escapes("/srv/ta\tb", "state", windows=False)

    @unittest.skipIf(os.name == "nt", "Windows names cannot hold a tab")
    def test_conversion_keeps_a_repository_whose_name_holds_a_tab(self) -> None:
        text = toml_settings("root /tmp\nprofile a 1\nrepo ta\tb a\n")
        self.assertEqual(load_document(text)["profiles"]["a"]["repos"], ["ta\tb"])

    def test_every_malformed_toml_text_is_a_config_error(self) -> None:
        for text in (
            "[profiles.a]\nreviews-per-hour = " + "9" * 5000 + "\n",
            "root = " + "[" * 5000,
            '["at line 999"]\n["at line 999"]\n',
        ):
            with self.subTest(text=text[:30]), self.assertRaisesRegex(ConfigError, "not valid TOML"):
                load_document(text)

    def test_an_unfinished_path_at_the_end_of_the_file_gets_the_hint(self) -> None:
        with self.assertRaisesRegex(ConfigError, "write a Windows path in single quotes"):
            load_document('root = "C:\\"')

    def test_a_byte_order_mark_is_accepted(self) -> None:
        self.assertEqual(load_document('\ufeffroot = "code"\n'), {"root": "code"})
        self.assertEqual(legacy_document("\ufeffroot code\n"), {"root": "code"})

    def test_the_backslash_hint_is_only_for_the_line_that_failed(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            load_document("root = 'C:\\code'\n[profiles.a\n")
        self.assertIn("not valid TOML", str(ctx.exception))
        self.assertNotIn("single quotes", str(ctx.exception))

    def test_limits_context_and_repositories_must_be_single_values(self) -> None:
        self.check_toml('[runner-limits]\nmemory = "4g pids=none"\n', "memory must be one value without spaces")
        self.check_toml('context = " colima "\n', "context must be one Docker context name")
        self.check_toml(
            '[profiles.a]\nreviews-per-hour = 1\nrepos = ["x", "./x"]\n', "repository 'x' is listed twice under 'a'"
        )

    def test_shell_quoting_covers_both_kinds_of_shell(self) -> None:
        self.assertEqual(_shell_quote("/srv/a&b/config.toml", posix=True), "'/srv/a&b/config.toml'")
        self.assertEqual(_shell_quote(r"C:\work&notes\config.toml", posix=False), r'"C:\work&notes\config.toml"')
        self.assertEqual(_shell_quote(r"C:\my work\config.toml", posix=False), r'"C:\my work\config.toml"')
        self.assertEqual(_shell_quote(r"C:\$team\it's\config.toml", posix=False), r"'C:\$team\it''s\config.toml'")
        # PowerShell ends a quoted string at curly quotes too.
        self.assertEqual(_shell_quote("C:\\$team\\D’Arcy", posix=False), "'C:\\$team\\D’’Arcy'")
        self.assertEqual(_shell_quote("C:\\a “b”", posix=False), "'C:\\a “b”'")
        self.assertEqual(_shell_quote(r"C:\work\config.toml", posix=False), r"C:\work\config.toml")

    def test_the_suggested_setup_command_quotes_the_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "my settings"
            base.mkdir()
            (base / "profiles.conf").write_text("root code\n", encoding="utf-8")
            conf = (base / "config.toml").absolute()
            quoted = f"'{conf}'" if os.name == "posix" else f'"{conf}"'
            with self.assertRaises(ConfigError) as ctx:
                parse_config(conf)
            self.assertIn(f"Run `fluffle --config {quoted} setup` to convert it", str(ctx.exception))

    def parse(self, text: str):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "code").mkdir()
            conf = base / "config.toml"
            conf.write_text(toml_settings(f"root {base / 'code'}\n" + text), encoding="utf-8")
            return parse_config(conf)

    def test_runner_limits_default_override_and_turn_off(self) -> None:
        self.assertEqual(self.parse("").runner_limits, RunnerLimits("4g", "2", 1024))
        self.assertEqual(self.parse("").runner_limits, DEFAULT_RUNNER_LIMITS)
        cases = {
            "runner-limits memory=8G\n": RunnerLimits("8g", "2", 1024),
            "runner-limits cpus=1.5 pids=4096\n": RunnerLimits("4g", "1.5", 4096),
            "runner-limits memory=3072m cpus=0.01 pids=64\n": RunnerLimits("3072m", "0.01", 64),
            "runner-limits memory=6m\n": RunnerLimits("6m", "2", 1024),
            "runner-limits memory=none cpus=NONE pids=none\n": RunnerLimits(None, None, None),
            "runner-limits   cpus=none\n": RunnerLimits("4g", None, 1024),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self.parse(text).runner_limits, expected)

    def test_runner_limits_accept_toml_numbers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "code").mkdir()
            conf = base / "config.toml"
            conf.write_text(
                f"root = {toml_path(base / 'code')}\n[runner-limits]\ncpus = 1.5\npids = 64\n", encoding="utf-8"
            )
            self.assertEqual(parse_config(conf).runner_limits, RunnerLimits("4g", "1.5", 64))

    def test_requests_is_a_valid_profile_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "code").mkdir()
            conf = base / "config.toml"
            conf.write_text(toml_settings(f"root {base / 'code'}\nprofile Requests 5\n"), encoding="utf-8")
            self.assertIn("Requests", parse_config(conf).profiles)

    def test_reserved_name_is_refused_when_existing_state_contains_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "code").mkdir()
            state_dir = base / "state"
            evidence_dir = state_dir / "data" / "evidence"
            evidence_dir.mkdir(parents=True)
            record = evidence_dir / "run.json"
            record.write_text('{"provider":"coderabbit"}', encoding="utf-8")
            conf = base / "config.toml"
            conf.write_text(
                f"root = {toml_path(base / 'code')}\nstate = {toml_path(state_dir)}\n"
                "[profiles.evidence]\nreviews-per-hour = 5\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ConfigError, "reserved for Fluffle state"):
                parse_config(conf)
            self.assertEqual(record.read_text(encoding="utf-8"), '{"provider":"coderabbit"}')

    def test_profile_record_with_a_leading_dash_is_refused_with_a_rename_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "code").mkdir()
            conf = base / "profiles.conf"
            conf.write_text(f"root {base / 'code'}\nprofile -team 5\n", encoding="utf-8")
            with self.assertRaisesRegex(
                ConfigError, r"line 2: profile '-team' cannot start with '-'; rename it in the settings file"
            ):
                parse_legacy_config(conf)

    def test_repo_record_with_a_leading_dash_profile_is_refused_with_a_rename_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "code").mkdir()
            conf = base / "profiles.conf"
            conf.write_text(f"root {base / 'code'}\nprofile normal 3\nrepo app -team\n", encoding="utf-8")
            with self.assertRaisesRegex(
                ConfigError, r"line 3: profile '-team' cannot start with '-'; rename it in the settings file"
            ):
                parse_legacy_config(conf)

    def test_profile_name_may_start_with_an_underscore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "code").mkdir()
            conf = base / "config.toml"
            conf.write_text(toml_settings(f"root {base / 'code'}\nprofile _team 5\n"), encoding="utf-8")
            self.assertIn("_team", parse_config(conf).profiles)

    def test_legacy_reader_converts_a_valid_old_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            (base / "code").mkdir()
            conf = base / "profiles.conf"
            conf.write_text("# old\n\nroot code\nprofile p 3\nrepo projects/a p\n", encoding="utf-8")
            config = parse_legacy_config(conf)
            self.assertEqual(config.root, base / "code")
            self.assertEqual(config.repos["projects/a"].profile, "p")
            config = parse_legacy_config(base / "elsewhere.conf", text="root code\n")
            self.assertEqual(config.profiles, {})
            with self.assertRaisesRegex(ConfigError, "cannot read"):
                parse_legacy_config(base / "absent.conf")

    def test_root_needs_a_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "profiles.conf"
            conf.write_text("root\n", encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "line 1: root needs a directory"):
                parse_legacy_config(conf)

    def test_empty_json_encoded_root_needs_a_directory(self) -> None:
        with self.assertRaisesRegex(ConfigError, "root needs a directory"):
            legacy_document('root-json ""\n')

    def test_invalid_json_encoded_root_is_rejected(self) -> None:
        with self.assertRaisesRegex(ConfigError, "root must be a valid path"):
            legacy_document('root-json "not-json\n')

    def test_non_string_json_encoded_root_is_rejected(self) -> None:
        with mock.patch("fluffle.config.json.loads", return_value=42):
            with self.assertRaisesRegex(ConfigError, "root must be a valid path"):
                legacy_document('root-json "some path"\n')

    def test_json_encoded_root_is_read_by_the_converter(self) -> None:
        self.assertEqual(legacy_document('root-json "some path"\n'), {"root": "some path"})

    def test_missing_root_and_missing_directory_and_unreadable_file(self) -> None:
        with self.assertRaisesRegex(ConfigError, "missing 'root"):
            legacy_document("profile p 3\n")

    def test_json_encoded_root_rejects_nul(self) -> None:
        with self.assertRaisesRegex(ConfigError, "root must be a valid path"):
            legacy_document('root-json "bad\\u0000root"\n')

    def test_deeply_nested_root_json_becomes_a_config_error(self) -> None:
        with self.assertRaisesRegex(ConfigError, "root must be a valid path"):
            legacy_document("root-json " + "[" * 1200 + "]" * 1200 + "\n")

    def test_huge_integer_root_json_becomes_a_config_error(self) -> None:
        with self.assertRaisesRegex(ConfigError, "root must be a valid path"):
            legacy_document("root-json " + "9" * 4301 + "\n")

    @unittest.skipIf(os.name == "nt", "Unknown home expansion differs on Windows")
    def test_unavailable_home_root_becomes_a_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "config.toml"
            conf.write_text(toml_settings("root ~fluffle-no-such-home-user/path\n"), encoding="utf-8")
            real_expanduser = Path.expanduser

            def unavailable(path: Path) -> Path:
                if str(path).startswith("~fluffle-no-such-home-user/"):
                    raise RuntimeError("home directory not found")
                return real_expanduser(path)

            with (
                mock.patch.object(Path, "expanduser", unavailable),
                self.assertRaisesRegex(ConfigError, "usable directory"),
            ):
                parse_config(conf)

    def test_missing_root_and_missing_config_become_config_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "config.toml"
            conf.write_text(toml_settings("root does-not-exist\n"), encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "root directory does not exist"):
                parse_config(conf)
            with self.assertRaisesRegex(ConfigError, "cannot read"):
                parse_config(Path(tmp) / "absent" / "config.toml")

    def test_a_settings_file_that_is_not_utf8_cannot_be_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "config.toml"
            conf.write_bytes(b'root = "\xff"\n')
            with self.assertRaisesRegex(ConfigError, "cannot read"):
                parse_config(conf)

    @unittest.skipIf(os.name == "nt", "Unknown home expansion differs on Windows")
    def test_unavailable_home_state_becomes_a_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "code").mkdir()
            conf = base / "config.toml"
            conf.write_text(toml_settings("root code\nstate ~fluffle-no-such-home-user/state\n"), encoding="utf-8")
            real_expanduser = Path.expanduser

            def unavailable(path: Path) -> Path:
                if str(path).startswith("~fluffle-no-such-home-user/"):
                    raise RuntimeError("home directory not found")
                return real_expanduser(path)

            with (
                mock.patch.object(Path, "expanduser", unavailable),
                self.assertRaisesRegex(ConfigError, "state is not a usable directory"),
            ):
                parse_config(conf)

    def test_unreadable_root_check_becomes_a_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "code"
            root.mkdir()
            root = root.resolve()
            conf = base / "config.toml"
            conf.write_text(toml_settings("root code\n"), encoding="utf-8")
            real_stat = Path.stat

            def inaccessible(path: Path, *args: object, **kwargs: object) -> os.stat_result:
                if path == root:
                    raise PermissionError("permission denied")
                return real_stat(path, *args, **kwargs)

            with mock.patch.object(Path, "stat", inaccessible):
                with self.assertRaises(ConfigError) as ctx:
                    parse_config(conf)
            message = str(ctx.exception)
            self.assertIn("root is not accessible", message)
            self.assertIn("point root in the settings file", message)
            self.assertNotIn("does not exist", message)

    def test_root_that_is_a_file_is_refused_without_claiming_it_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "not-a-dir").write_text("x", encoding="utf-8")
            conf = base / "config.toml"
            conf.write_text(toml_settings("root not-a-dir\n"), encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "root is not a directory") as ctx:
                parse_config(conf)
            self.assertNotIn("does not exist", str(ctx.exception))

    def test_relative_root_and_state_are_resolved_from_the_settings_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            (base / "code").mkdir()
            conf = base / "config.toml"
            conf.write_text(toml_settings("root code\nstate state-elsewhere\n"), encoding="utf-8")
            config = parse_config(conf)
            self.assertEqual(config.root, (base / "code").resolve())
            self.assertEqual(config.state_dir, (base / "state-elsewhere").resolve())

    def test_home_relative_state_is_expanded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "config.toml"
            (Path(tmp) / "code").mkdir()
            conf.write_text(toml_settings(f"root {Path(tmp) / 'code'}\nstate ~/fluffle-state-test\n"), encoding="utf-8")
            config = parse_config(conf)
            self.assertEqual(config.state_dir, (Path.home() / "fluffle-state-test").resolve())

    def test_profile_lookup_for_an_unknown_name(self) -> None:
        ws = Workspace(self)
        for name in ("evidence", "two words"):  # names that 'profile add' refuses
            with self.assertRaisesRegex(ConfigError, "to see configured profiles[.]$"):
                ws.config().profile(name)
        with self.assertRaisesRegex(ConfigError, "Unknown profile"):
            parse_config(ws.conf).profile("nobody")


class SettingsRenderTests(unittest.TestCase):
    def test_text_with_only_comments_is_not_mistaken_for_the_old_format(self) -> None:
        from fluffle.config import load_document

        with self.assertRaisesRegex(ConfigError, "not valid TOML"):
            load_document("# a comment\n\n[[broken\n")
        with self.assertRaisesRegex(ConfigError, "not valid TOML"):
            load_document("# a comment with a control character \x01\n")

    def test_values_that_toml_cannot_hold_are_refused_before_writing(self) -> None:
        from fluffle.config import render_settings

        with self.assertRaisesRegex(ConfigError, "cannot be stored in the settings file"):
            render_settings({"root": "/code/\udcff"})
        with self.assertRaisesRegex(ConfigError, "cannot be stored in the settings file"):
            render_settings({"root": "/code", "runner-limits": {"pids": True}})

    def test_rendered_values_read_back_unchanged(self) -> None:
        import tomllib

        from fluffle.config import render_settings

        doc = {
            "root": 'C:\\code "x"\ttab\u007f',
            "context": "colima",
            "runner-limits": {"memory": "4g", "cpus": 1.5, "pids": 1024},
            "profiles": {"team-a": {"reviews-per-hour": 3, "repos": ["b", "A"]}},
        }
        read = tomllib.loads(render_settings(doc))
        self.assertEqual(read["root"], doc["root"])
        self.assertEqual(read["runner-limits"], doc["runner-limits"])
        self.assertEqual(read["profiles"]["team-a"]["repos"], ["A", "b"])


class StateEdgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = State(Path(self._tmp.name) / "state")

    @unittest.skipUnless(os.name == "posix", "POSIX file permissions")
    def test_restrict_sets_private_mode_and_ignores_missing_files(self) -> None:
        existing = Path(self._tmp.name) / "existing"
        existing.touch()
        existing.chmod(0o644)
        state.restrict(existing, 0o600)
        self.assertEqual(existing.stat().st_mode & 0o777, 0o600)
        state.restrict(Path(self._tmp.name) / "missing", 0o600)

    def test_restrict_skips_chmod_on_windows(self) -> None:
        windows_os = SimpleNamespace(name="nt", chmod=mock.Mock())
        with mock.patch.object(state, "os", windows_os):
            state.restrict(Path(self._tmp.name), 0o400)
        windows_os.chmod.assert_not_called()

    def test_parse_utc_handles_empty_and_bad_input(self) -> None:
        self.assertIsNone(parse_utc_iso(None))
        self.assertIsNone(parse_utc_iso("yesterday"))
        self.assertEqual(parse_utc_iso("2026-12-01T12:00:00Z").hour, 12)

    def test_request_ids_are_unique_and_well_formed(self) -> None:
        a, b = state.make_request_id(), state.make_request_id()
        self.assertNotEqual(a, b)
        self.assertRegex(a, r"^\d{8}T\d{6}Z-\d+-[0-9a-f]{32}$")

    def test_process_started_identifies_a_live_process(self) -> None:
        own = state.process_started(os.getpid())
        self.assertTrue(own)
        self.assertEqual(state.process_started(os.getpid()), own)

    def test_process_started_returns_none_when_ps_fallback_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            platform = mock.Mock()
            platform.name = "posix"
            platform.environ = os.environ
            proc_path = Path(tmp)
            outcomes = (
                (subprocess.CompletedProcess([], 0, stdout="started", stderr=""), "started"),
                (subprocess.CompletedProcess([], 0, stdout="", stderr=""), None),
                (subprocess.CompletedProcess([], 1, stdout="", stderr=""), None),
                (OSError("no ps"), None),
                (subprocess.TimeoutExpired("ps", 5), None),
            )
            for outcome, expected in outcomes:
                with (
                    self.subTest(outcome=type(outcome).__name__),
                    mock.patch.object(state, "os", platform),
                    mock.patch.object(state.subprocess, "run", side_effect=[outcome]) as run,
                ):
                    self.assertEqual(state.process_started(1, proc_path), expected)
                    run.assert_called_once()

    def test_linux_process_marker_uses_boot_id_and_start_ticks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            (proc / "self").mkdir()
            (proc / "self" / "stat").write_text("1 (x) S", encoding="ascii")
            self.assertIsNone(state.process_started(42, proc))
            (proc / "sys/kernel/random").mkdir(parents=True)
            (proc / "sys/kernel/random/boot_id").write_text("boot-1\n", encoding="ascii")
            (proc / "42").mkdir()
            fields = " ".join(str(n) for n in range(4, 24))  # field numbers after the state (3)
            (proc / "42" / "stat").write_text(f"42 (odd ) name) S {fields}", encoding="ascii")
            self.assertEqual(state._linux_process_started(42, proc), "boot-1:22")
            (proc / "42" / "stat").write_text("42 (short) S 1 2", encoding="ascii")
            self.assertIsNone(state._linux_process_started(42, proc))
            (proc / "42" / "stat").write_text(f"42 (zombie) Z {fields}", encoding="ascii")
            self.assertIsNone(state._linux_process_started(42, proc))
            self.assertIsNone(state._linux_stat_fields(99, proc))

    def test_pid_alive_on_posix(self) -> None:
        with mock.patch.object(state, "os", mock.Mock(name="posix_os")) as platform:
            platform.name = "posix"
            probe = platform.kill
            with tempfile.TemporaryDirectory() as tmp:
                self.assertTrue(pid_alive(1, Path(tmp) / "no-proc"))
            probe.side_effect = ProcessLookupError
            with tempfile.TemporaryDirectory() as tmp:
                self.assertFalse(pid_alive(1, Path(tmp) / "no-proc"))
            probe.side_effect = PermissionError
            with tempfile.TemporaryDirectory() as tmp:
                self.assertTrue(pid_alive(1, Path(tmp) / "no-proc"))

    def test_pid_alive_rejects_a_linux_zombie(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            (proc / "self").mkdir()
            (proc / "self" / "stat").write_text("1 (self) S 1", encoding="ascii")
            (proc / "42").mkdir()
            stat = proc / "42" / "stat"
            stat.write_text("42 (worker) Z 1 2", encoding="ascii")
            with mock.patch.object(state, "os", mock.Mock(name="posix_os")) as platform:
                platform.name = "posix"
                self.assertFalse(pid_alive(42, proc))
                stat.write_text("42 (worker) S 1 2", encoding="ascii")
                self.assertTrue(pid_alive(42, proc))
                self.assertTrue(pid_alive(99, proc))

    def test_pid_alive_on_unknown_platform_assumes_liveness(self) -> None:
        with mock.patch.object(state, "os", mock.Mock()) as platform:
            platform.name = "unknown"
            self.assertTrue(pid_alive(999999999))

    def test_lock_propagates_other_os_errors(self) -> None:
        lock = self.state.root / "x.lock"
        with mock.patch.object(state, "_lock_file_descriptor", side_effect=OSError(errno.EIO, "test error")):
            with self.assertRaises(OSError) as caught:
                with file_lock(lock):
                    self.fail("entered without acquiring the lock")
        self.assertEqual(caught.exception.errno, errno.EIO)
        with file_lock(lock):
            self.assertTrue(lock.exists())

    def test_running_entry_for_a_dead_process_is_removed(self) -> None:
        self.state.mark_running(
            "rid-dead",
            {"profile": "p", "repository": "r", "branch": "b", "started_at_utc": utc_iso(), "pid": 999999999},
        )
        with (
            mock.patch.object(state, "pid_alive", return_value=False),
            mock.patch.object(state.os, "unlink", side_effect=OSError),
        ):
            self.assertEqual(self.state.list_running(), [])  # unlink failure is tolerated

    def test_running_entry_started_too_long_ago_is_ignored(self) -> None:
        self.state.mark_running(
            "rid-old",
            {
                "profile": "p",
                "repository": "r",
                "branch": "b",
                "started_at_utc": utc_iso(time.time() - 3 * 86400),
                "pid": os.getpid(),
            },
        )
        self.assertEqual(self.state.list_running(), [])

    def test_running_info_handles_missing_and_non_object_files(self) -> None:
        self.assertIsNone(self.state.running_info("missing"))
        self.state.running_dir().mkdir(parents=True)
        (self.state.running_dir() / "list.json").write_text("[1]", encoding="utf-8")
        self.assertIsNone(self.state.running_info("list"))

    def test_clear_running_tolerates_missing_files(self) -> None:
        self.state.clear_running("never-existed")

    def test_report_file_refuses_paths_outside_data(self) -> None:
        self.assertIsNone(self.state.report_file(None))
        self.assertIsNone(self.state.report_file("../../etc/passwd"))
        self.assertIsNone(self.state.report_file("data/missing.txt"))


class ReviewHelperTests(unittest.TestCase):
    def test_linked_worktree_points_at_the_shared_git_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            main_git = base / "main" / ".git"
            (main_git / "worktrees" / "wt").mkdir(parents=True)
            (main_git / "worktrees" / "wt" / "commondir").write_text("../..\n", encoding="utf-8")
            (main_git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (main_git / "objects").mkdir()
            wt = base / "wt"
            wt.mkdir()
            (wt / ".git").write_text(f"gitdir: {main_git / 'worktrees' / 'wt'}\n", encoding="utf-8")
            (main_git / "worktrees" / "wt" / "gitdir").write_text(f"{wt / '.git'}\n", encoding="utf-8")
            (main_git / "worktrees" / "wt" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            self.assertEqual(review.git_common_dir(wt, base), main_git.resolve())
            before = review.admit_metadata(wt, base)
            admin = main_git / "worktrees" / "wt"
            saved = admin.rename(base / "saved")
            shutil.copytree(saved, admin)
            after = review.admit_metadata(wt, base)
            self.assertTrue(after.usable)
            self.assertEqual(before.identity, after.identity)
            self.assertNotEqual(before, after)
            with mock.patch.object(Path, "open", side_effect=OSError) as read:
                self.assertFalse(review.admit_metadata(wt, base).usable)
                read.assert_called_once()

    def test_worktree_without_commondir_is_not_usable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            gitdir = base / "gd"
            gitdir.mkdir()
            (base / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
            (gitdir / "gitdir").write_text(f"{base / '.git'}\n", encoding="utf-8")
            (gitdir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            # Git cannot use this admin directory without commondir, so it must not be mounted or admitted.
            self.assertIsNone(review.git_common_dir(base, base))
            self.assertTrue(review.linked_metadata_is_broken(base, base))

    def test_metadata_that_does_not_link_back_is_never_mounted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            gitdir = base / "gd"
            gitdir.mkdir()
            (base / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
            # No backlink at all.
            self.assertIsNone(review.git_common_dir(base, base))
            # A backlink that names some other checkout.
            (gitdir / "gitdir").write_text(f"{base / 'elsewhere' / '.git'}\n", encoding="utf-8")
            (gitdir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            self.assertIsNone(review.git_common_dir(base, base))

    def test_relative_backlink_is_resolved_from_the_admin_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            main_git = base / "main" / ".git"
            admin = main_git / "worktrees" / "wt"
            admin.mkdir(parents=True)
            (admin / "commondir").write_text("../..\n", encoding="utf-8")
            (main_git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (main_git / "objects").mkdir()
            wt = base / "wt"
            wt.mkdir()
            dot_git = wt / ".git"
            dot_git.write_text(f"gitdir: {admin}\n", encoding="utf-8")
            (admin / "gitdir").write_text(os.path.relpath(dot_git, admin) + "\n", encoding="utf-8")
            (admin / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            self.assertEqual(review.git_common_dir(wt, base), main_git.resolve())
            self.assertFalse(review.linked_metadata_is_broken(wt, base))

    def test_linked_metadata_is_broken_only_for_an_unmountable_pointer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self.assertFalse(review.linked_metadata_is_broken(base, base))  # no .git at all
            (base / ".git").mkdir()
            self.assertFalse(review.linked_metadata_is_broken(base, base))  # an ordinary checkout
            broken = base / "broken"
            broken.mkdir()
            gitdir = base / "gd"
            gitdir.mkdir()
            (broken / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
            self.assertTrue(review.linked_metadata_is_broken(broken, base))

    def test_separate_git_directory_is_mounted_and_is_not_broken(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = base / "store.git"
            (store / "objects").mkdir(parents=True)
            (store / "refs").mkdir()
            (store / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (store / "config").write_text("[fluffle]\n\tcheckout = ../checkout\n", encoding="utf-8")
            checkout = base / "checkout"
            checkout.mkdir()
            (checkout / ".git").write_text(f"gitdir: {store}\n", encoding="utf-8")
            self.assertEqual(review.git_common_dir(checkout, base), store.resolve())
            self.assertFalse(review.linked_metadata_is_broken(checkout, base))
            # HEAD must be a file: a directory of that name is not a Git directory.
            (store / "HEAD").unlink()
            (store / "HEAD").mkdir()
            self.assertIsNone(review.git_common_dir(checkout, base))
            (store / "HEAD").rmdir()
            (store / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            # The runner receives exactly this directory, and docker mounts every extra path read-only.
            self.assertEqual(review._mounts_of(review.admit_metadata(checkout, base)), [store.resolve()])
            # Without a config, nothing says which checkout the directory belongs to.
            (store / "config").unlink()
            self.assertIsNone(review.git_common_dir(checkout, base))

    def test_a_git_file_may_not_lead_to_another_repository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}

            def git(*args: str) -> None:
                subprocess.run(["git", *args], check=True, capture_output=True, env=env)

            root = base / "root"
            checkout = root / "checkout"
            checkout.mkdir(parents=True)
            dot_git = checkout / ".git"
            git("init", "-q", str(root / "other"))
            git("init", "-q", "--bare", str(root / "mirror.git"))
            git("init", "-q", f"--separate-git-dir={base / 'outside.git'}", str(base / "elsewhere"))
            git("init", "-q", f"--separate-git-dir={root / 'module.git'}", str(root / "module"))
            git("config", "--file", str(base / "outside.git" / "config"), "fluffle.checkout", str(checkout))
            for gitdir in (root / "other" / ".git", root / "mirror.git", base / "outside.git", root / "module.git"):
                with self.subTest(gitdir.name):
                    dot_git.write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
                    self.assertFalse(review.admit_metadata(checkout, root).usable)
                    self.assertTrue(review.linked_metadata_is_broken(checkout, root))
            # Hand-made worktree metadata links back to the checkout, but its commondir names another repository.
            forged = checkout / ".admin"
            forged.mkdir()
            (forged / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (forged / "gitdir").write_text(f"{dot_git}\n", encoding="utf-8")
            (forged / "commondir").write_text(f"{root / 'other' / '.git'}\n", encoding="utf-8")
            dot_git.write_text("gitdir: .admin\n", encoding="utf-8")
            self.assertFalse(review.admit_metadata(checkout, root).usable)
            # Git records no checkout for a separate directory. The person names it, and only that one may use it.
            self.assertFalse(review.admit_metadata(root / "module", root).usable)
            git("config", "--file", str(root / "module.git" / "config"), "fluffle.checkout", str(root / "module"))
            self.assertTrue(review.admit_metadata(root / "module", root).usable)
            dot_git.write_text(f"gitdir: {root / 'module.git'}\n", encoding="utf-8")
            self.assertFalse(review.admit_metadata(checkout, root).usable)
            # core.bare may stand in the worktree settings alone.
            settings = root / "module.git" / "config.worktree"
            settings.write_text("[core]\n\tbare = true\n", encoding="utf-8")
            self.assertFalse(review.admit_metadata(root / "module", root).usable)
            settings.unlink()
            git("config", "--file", str(root / "module.git" / "config"), "--unset", "fluffle.checkout")
            # A submodule's Git directory names the one checkout it belongs to.
            git("config", "--file", str(root / "module.git" / "config"), "core.worktree", "../module")
            dot_git.write_text(f"gitdir: {root / 'module.git'}\n", encoding="utf-8")
            self.assertFalse(review.admit_metadata(checkout, root).usable)
            self.assertEqual(review.git_common_dir(root / "module", root), (root / "module.git").resolve())

            # A disk that ignores case accepts the root in another spelling.
            def same(one: Path, two: Path) -> bool:
                return str(one.resolve()).casefold() == str(two.resolve()).casefold()

            with mock.patch.object(review, "_same_folder", side_effect=same):
                self.assertTrue(review.admit_metadata(root / "module", root.with_name("ROOT")).usable)

    @unittest.skipIf(os.name == "nt", "creating symlinks on Windows needs extra rights")
    def test_a_git_folder_may_not_borrow_another_repository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
            other = root / "other" / ".git"
            subprocess.run(["git", "init", "-q", str(other.parent)], check=True, env=env)

            def checkout(name: str) -> Path:
                subprocess.run(["git", "init", "-q", str(root / name)], check=True, env=env)
                self.assertTrue(review.admit_metadata(root / name, root).usable)
                return root / name / ".git"

            linked = root / "linked"
            linked.mkdir()
            (linked / ".git").symlink_to(other, target_is_directory=True)
            (checkout("common") / "commondir").write_text("../../other/.git\n", encoding="utf-8")
            for name in ("objects", "refs"):
                part = checkout(name) / name
                part.rename(root / f"old-{name}")
                part.symlink_to(other / name, target_is_directory=True)
            (checkout("packed") / "packed-refs").symlink_to(other / "HEAD")
            (checkout("branch") / "refs" / "heads" / "main").symlink_to(other / "HEAD")
            pack = checkout("pack") / "objects" / "pack" / "pack-1.pack"
            pack.parent.mkdir(exist_ok=True)
            pack.symlink_to(other / "HEAD")
            borrowed = checkout("settings") / "config"
            borrowed.unlink()
            borrowed.symlink_to(other / "config")
            (checkout("dangling") / "commondir").symlink_to(root / "missing")
            settings = checkout("files") / "config"
            settings.write_text(settings.read_text() + "[core]\n\tworktree = ../../other\n", encoding="utf-8")
            # Links in two steps: the first stays inside, the second leaves.
            steps = checkout("steps")
            (steps / "x").mkdir()
            (steps / "x" / "v").symlink_to(other / "refs" / "heads", target_is_directory=True)
            (steps / "refs" / "heads").rename(steps / "old-heads")
            (steps / "refs" / "heads").symlink_to("../x", target_is_directory=True)
            # A symbolic ref may name any file in the Git directory, also through a link that is allowed there.
            for name, target in (("pseudo", "FOO"), ("shared", "hooks/heads/main"), ("climbs", "refs/../FOO")):
                (checkout(name) / "refs" / "heads" / "main").write_text(f"ref: {target}\n", encoding="utf-8")
            spelled = checkout("spelled")
            (spelled / "refs" / "heads" / "main").write_text("ref: hooks/heads/main\n", encoding="utf-8")
            (spelled / "refs").rename(spelled / "other-name")
            (spelled / "other-name").rename(spelled / "REFS")  # still refs/ on a disk that ignores case
            with (checkout("huge") / "junk").open("wb") as junk:
                junk.write(b"ref: refs/heads/main")
                junk.truncate(1 << 40)  # takes no space on disk, and could not be read into memory
            # Another repository's objects or refs, named without any link.
            (checkout("shares") / "objects" / "info" / "alternates").write_text(f"{other / 'objects'}\n")
            for name, storage in (("stored", f"files://{other}"), ("newer", "unknown")):
                with (checkout(name) / "config").open("a", encoding="utf-8") as settings:
                    settings.write(f"[extensions]\n\trefStorage = {storage}\n")
            logs = checkout("logs") / "logs"
            logs.symlink_to(other / "logs", target_is_directory=True)
            (checkout("named") / "refs" / "heads" / "oneMSG").write_text("ref: FOO\n", encoding="utf-8")
            (checkout("trunk") / "trunk").symlink_to(other / "HEAD")
            climbing = checkout("head") / "HEAD"
            climbing.unlink()
            climbing.symlink_to("refs/../../../other/.git/HEAD")
            os.mkfifo(checkout("fifo") / "refs" / "heads" / "main")
            names = "linked common objects refs packed branch pack settings dangling files fifo"
            names += " steps pseudo shared climbs spelled huge shares stored newer logs named trunk head"
            for name in names.split():
                with self.subTest(name):
                    self.assertFalse(review.admit_metadata(root / name, root).usable)
            # A loop of links makes Path.resolve raise before Python 3.13: refused, not a crash.
            with mock.patch.object(review, "_borrows_history", side_effect=RuntimeError("Symlink loop")):
                self.assertFalse(review.admit_metadata(other.parent, root).usable)
            # Shared hooks are common, and Fluffle's Git calls never run them.
            hooks = checkout("hooks") / "hooks"
            hooks.rename(root / "shared-hooks")
            hooks.symlink_to(root / "shared-hooks", target_is_directory=True)
            self.assertTrue(review.admit_metadata(root / "hooks", root).usable)
            # Free text is not a ref, and neither is the socket of Git's file monitor.
            (hooks.parent / "COMMIT_EDITMSG").write_text("ref: explain", encoding="utf-8")
            (hooks.parent / "description").write_text("ref: release documentation", encoding="utf-8")
            resolution = hooks.parent / "rr-cache" / "0a" / "postimage"
            resolution.parent.mkdir(parents=True)
            resolution.write_text("ref: main\n", encoding="utf-8")
            # A socket's path may hold only about 100 characters, so bind it by its name alone.
            with contextlib.chdir(hooks.parent), socket.socket(socket.AF_UNIX) as monitor:
                monitor.bind("monitor.ipc")
            self.assertTrue(review.admit_metadata(root / "hooks", root).usable)
            # A folder that cannot be listed could hide a link that Git still opens.
            closed = hooks.parent / "refs" / "heads"
            closed.chmod(0o311)
            listed = os.geteuid() == 0  # root may list every folder
            self.assertEqual(review.admit_metadata(root / "hooks", root).usable, listed)
            closed.chmod(0o755)
            # A space at the end belongs to the name, both ways round.
            spaced = checkout("other ")
            self.assertTrue(review.admit_metadata(spaced.parent, root).usable)
            settings = other / "config"
            before = settings.read_text(encoding="utf-8")
            settings.write_text(before + '[core]\n\tworktree = "../../other "\n', encoding="utf-8")
            self.assertFalse(review.admit_metadata(other.parent, root).usable)
            settings.write_text(before, encoding="utf-8")
            late = subprocess.TimeoutExpired("git", 60)
            with mock.patch.object(review.subprocess, "run", side_effect=late):
                self.assertFalse(review.admit_metadata(other.parent, root).usable)
            # A link that stays inside the Git folder is an old but valid way to write HEAD.
            head = checkout("inside") / "HEAD"
            (head.parent / "refs" / "heads" / "main").write_text("", encoding="utf-8")
            head.unlink()
            head.symlink_to("refs/heads/main")
            self.assertTrue(review.admit_metadata(root / "inside", root).usable)
            # The same rules hold for linked metadata: a worktree's own core.worktree may not name other files.
            env |= {"GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a@example.com"}
            env |= {"GIT_COMMITTER_NAME": "A", "GIT_COMMITTER_EMAIL": "a@example.com"}
            main = str(other.parent)
            subprocess.run(["git", "-C", main, "commit", "-q", "--allow-empty", "-m", "x"], check=True, env=env)
            subprocess.run(["git", "-C", main, "worktree", "add", "-q", str(root / "wt")], check=True, env=env)
            self.assertEqual(review.git_common_dir(root / "wt", root), other.resolve())
            with mock.patch.object(review, "_git_exact", return_value=str(root / "files")):
                self.assertFalse(review.admit_metadata(root / "wt", root).usable)
            # Neither the worktree's own metadata nor the repository it belongs to may take history from elsewhere.
            for link in (other / "worktrees" / "wt" / "index", other / "packed-refs"):
                with self.subTest(link.name):
                    link.unlink(missing_ok=True)
                    link.symlink_to(root / "branch" / ".git" / "HEAD")
                    self.assertFalse(review.admit_metadata(root / "wt", root).usable)
                    link.unlink()
                    self.assertTrue(review.admit_metadata(root / "wt", root).usable)
            # A linked worktree's own refs follow the same rule.
            own = other / "worktrees" / "wt" / "refs" / "worktree" / "mine"
            own.parent.mkdir(parents=True)
            for ref in (own, other / "worktrees" / "wt" / "OTHER_HEAD"):
                with self.subTest(ref.name):
                    ref.write_text("ref: FOO\n", encoding="utf-8")
                    self.assertFalse(review.admit_metadata(root / "wt", root).usable)
                    ref.unlink()
                    self.assertTrue(review.admit_metadata(root / "wt", root).usable)
            for pointer in (other / "worktrees" / "wt" / "commondir", root / "wt" / ".git"):
                with self.subTest(pointer.name):
                    pointer.rename(root / "kept")
                    pointer.symlink_to(root / "kept")
                    self.assertFalse(review.admit_metadata(root / "wt", root).usable)
                    pointer.unlink()
                    (root / "kept").rename(pointer)
                    self.assertTrue(review.admit_metadata(root / "wt", root).usable)

    @unittest.skipIf(os.name == "nt", "Windows drops a space at the end of a name")
    def test_git_must_open_the_directory_that_was_checked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
            env |= {"GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a@example.com"}
            env |= {"GIT_COMMITTER_NAME": "A", "GIT_COMMITTER_EMAIL": "a@example.com"}

            def git(*args: object) -> None:
                subprocess.run(["git", *map(str, args)], check=True, capture_output=True, env=env)

            def usable(name: str) -> bool:
                return review.admit_metadata(root / name, root).usable

            git("init", "-q", root / "other")
            git("-C", root / "other", "commit", "-q", "--allow-empty", "-m", "private")
            # A space at the end of the name in a .git file.
            git("init", "-q", f"--separate-git-dir={root / 'apart.git'}", root / "apart")
            git("config", "--file", root / "apart.git" / "config", "fluffle.checkout", root / "apart")
            self.assertTrue(usable("apart"))
            (root / "apart.git ").symlink_to(root / "other" / ".git", target_is_directory=True)
            (root / "apart" / ".git").write_text(f"gitdir: {root / 'apart.git'} \n", encoding="utf-8")
            with mock.patch.object(review, "_git_directories", return_value=((root / "apart.git").resolve(),) * 2):
                self.assertFalse(usable("apart"))  # also when only Git reads the name that way
            self.assertFalse(usable("apart"))
            (root / "apart" / ".git").write_text(f"gitdir:{root / 'apart.git'}\n", encoding="utf-8")
            self.assertFalse(usable("apart"))
            # The same in a linked worktree's commondir.
            git("init", "-q", root / "main")
            git("-C", root / "main", "commit", "-q", "--allow-empty", "-m", "x")
            git("-C", root / "main", "worktree", "add", "-q", root / "wt")
            self.assertTrue(usable("wt"))
            shutil.copytree(root / "main" / ".git", root / "copy", ignore=shutil.ignore_patterns("worktrees"))
            (root / "copy").rename(root / "main" / ".git" / "worktrees" / ".. ")
            (root / "main" / ".git" / "worktrees" / "wt" / "commondir").write_text("../.. \n", encoding="utf-8")
            self.assertFalse(usable("wt"))
            # A carriage return in a name, beside a clean directory whose name has a line feed there.
            for name, pointer in (("returned", b"gitdir: g\r/h\n"), ("fed", b"gitdir: g\n/h\n")):
                (root / name).mkdir()
                shutil.copytree(root / "main" / ".git", root / name / "g\n" / "h")
                (root / name / "g\r").mkdir()
                shutil.copytree(root / "other" / ".git", root / name / "g\r" / "h")
                (root / name / ".git").write_bytes(pointer)
                self.assertFalse(usable(name))
            # A line feed in the real path is refused as well, also when a .git file reaches it through a link.
            git("init", "-q", root / "line\nfeed")
            self.assertFalse(usable("line\nfeed"))
            (root / "linked").mkdir()
            broken = root / "x\ny.git"
            git("init", "-q", f"--separate-git-dir={broken}", root / "linked" / "made")
            git("config", "--file", broken / "config", "fluffle.checkout", root / "linked" / "made")
            (root / "short").symlink_to(broken, target_is_directory=True)
            (root / "linked" / "made" / ".git").write_text(f"gitdir: {root / 'short'}\n", encoding="utf-8")
            self.assertFalse(usable("linked/made"))
            # A working folder that is a bare repository itself, beside a .git that Git does not accept.
            git("clone", "-q", "--bare", root / "other", root / "both")
            git("init", "-q", root / "plain")
            (root / "plain" / ".git").rename(root / "both" / ".git")
            self.assertTrue(usable("both"))
            (root / "both" / ".git" / "HEAD").write_text("junk\n", encoding="utf-8")
            self.assertFalse(usable("both"))

    def test_a_path_from_git_does_not_depend_on_the_code_page_of_the_system(self) -> None:
        answer = subprocess.CompletedProcess([], 0, "/code/Zoë \r\n".encode())  # Git always writes UTF-8
        with mock.patch.object(review.subprocess, "run", return_value=answer) as run:
            self.assertEqual(review._git_exact(Path("."), "rev-parse"), "/code/Zoë \r")
        self.assertFalse({"text", "encoding", "universal_newlines"} & set(run.call_args.kwargs))
        with tempfile.TemporaryDirectory() as tmp:
            env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
            subprocess.run(["git", "init", "-q", str(Path(tmp) / "Zoë")], check=True, env=env)
            self.assertTrue(review.admit_metadata(Path(tmp) / "Zoë", Path(tmp)).usable)

    def test_an_oversized_pointer_file_is_refused_without_reading_it_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pointer = Path(tmp) / "checkout" / ".git"
            pointer.parent.mkdir()
            with pointer.open("wb") as stream:
                stream.write(b"gitdir: x")
                stream.truncate(1 << 30)
            with self.assertRaisesRegex(ValueError, "oversized"):
                review._pointer(pointer)
            self.assertFalse(review.admit_metadata(pointer.parent, Path(tmp)).usable)

    def test_folders_that_differ_only_by_case_are_told_apart(self) -> None:
        """Python on Windows takes App and app for one path, but a folder there can hold both."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}

            def git(*args: object) -> None:
                command = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *map(str, args)]
                subprocess.run(command, check=True, capture_output=True, env=env)

            git("init", "-q", root / "main")
            git("-C", root / "main", "commit", "-q", "--allow-empty", "-m", "x")
            git("-C", root / "main", "worktree", "add", "-q", root / "tree")
            git("init", "-q", root / "other")
            (root / "other" / ".git").rename(root / "unused")
            shutil.copy(root / "tree" / ".git", root / "other" / ".git")
            (root / "linked").mkdir()
            os.link(root / "tree" / ".git", root / "linked" / ".git")
            self.assertFalse(review.admit_metadata(root / "linked", root).usable)
            outer = review.admit_metadata(root / "main", root)
            with (
                mock.patch.object(Path, "__eq__", return_value=True),
                mock.patch.object(Path, "__ne__", return_value=False),
            ):
                self.assertFalse(review.admit_metadata(root / "other", root).usable)
                with mock.patch.object(review, "_review_directory", return_value=(root / "tree", None)):
                    self.assertIsNone(review._selected_checkout(root / "main", outer, ["--dir", "x"]))
            self.assertTrue(review.admit_metadata(root / "tree", root).usable)

    def test_dir_may_not_select_another_repository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}

            def git(*args: object) -> None:
                subprocess.run(["git", *map(str, args)], check=True, capture_output=True, env=env)

            repo = root / "app"
            for folder in (root / "private", repo, repo / "own"):
                git("init", "-q", folder)
            (repo / "own" / "deep").mkdir()
            (repo / "plain").mkdir()
            (repo / "claims").mkdir()
            (repo / "claims" / ".git").write_text(f"gitdir: {root / 'private' / '.git'}\n", encoding="utf-8")
            git("init", "-q", "--bare", repo / "shape")
            # Git also accepts these as repositories: objects and refs from a commondir, or an unborn linked HEAD.
            (repo / "borrowed").mkdir()
            (repo / "borrowed" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (repo / "borrowed" / "commondir").write_text(f"{root / 'private' / '.git'}\n", encoding="utf-8")
            (repo / "dangling" / "objects" / "info").mkdir(parents=True)
            (repo / "dangling" / "refs").mkdir()
            alternates = repo / "dangling" / "objects" / "info" / "alternates"
            alternates.write_text(f"{root / 'private' / '.git' / 'objects'}\n", encoding="utf-8")
            if os.name != "nt":
                (repo / "dangling" / "HEAD").symlink_to("refs/heads/main")
            outer = review.admit_metadata(repo, root)
            for args in ([], ["--dir", "."], ["--dir", "plain"]):
                self.assertEqual(review._selected_checkout(repo, outer, args), repo)
            self.assertIsNone(review._selected_checkout(repo, outer, ["--dir", "missing"]))
            names = ["own", "/repo/own/deep", "claims", "shape", "borrowed"]
            for name in (*names, *(["dangling"] if os.name != "nt" else [])):
                with self.subTest(name):
                    self.assertIsNone(review._selected_checkout(repo, outer, ["--dir", name]))
            with mock.patch.object(review, "_opens_same_repository", side_effect=OSError("Git did not answer")):
                self.assertIsNone(review._selected_checkout(repo, outer, ["--dir", "plain"]))
            with mock.patch.object(review, "_git_exact", side_effect=[None, None, None, "/elsewhere"]):
                self.assertFalse(review._opens_same_repository(repo, repo))

    @unittest.skipIf(os.name == "nt", "named pipes in a folder are a POSIX feature")
    def test_a_named_pipe_anywhere_git_reads_is_refused_without_waiting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
            subprocess.run(["git", "init", "-q", str(root / "app")], check=True, env=env)
            gitdir = root / "app" / ".git"
            (gitdir / "modules" / "part").mkdir(parents=True)
            (gitdir / "info" / "missing").symlink_to("nowhere")
            self.assertTrue(review.admit_metadata(root / "app", root).usable)
            places = "packed-refs shallow index config objects/ab info/exclude modules/part/HEAD".split()
            for place in places:
                with self.subTest(place):
                    path, kept = gitdir / place, root / "kept"
                    if path.exists():
                        path.rename(kept)
                    os.mkfifo(path)
                    with mock.patch.object(review, "_git_exact", side_effect=AssertionError("Git would wait")):
                        self.assertFalse(review.admit_metadata(root / "app", root).usable)
                    path.unlink()
                    if kept.exists():
                        kept.rename(path)
            self.assertTrue(review.admit_metadata(root / "app", root).usable)

    def test_a_folder_called_git_is_refused_in_every_spelling_the_disk_accepts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
            subprocess.run(["git", "init", "-q", str(root / "other")], check=True, env=env)
            (root / "checkout").mkdir()
            (root / "checkout" / ".git").write_text(f"gitdir: {root / 'other' / '.GIT'}\n", encoding="utf-8")
            self.assertFalse(review.admit_metadata(root / "checkout", root).usable)

    def test_files_that_git_removes_during_the_check_do_not_matter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "index.lock"
            self.assertFalse(review._is_link(str(missing)))
            self.assertFalse(review._leaves_refs(str(missing), in_refs=True))
            with mock.patch.object(os.path, "isfile", return_value=True):
                self.assertFalse(review._leaves_refs(str(missing)))
            review._refuse_unreadable(FileNotFoundError())
            with self.assertRaises(PermissionError):
                review._refuse_unreadable(PermissionError())

    @unittest.skipUnless(os.name == "posix", "POSIX FIFOs and no-follow opens")
    def test_ref_replaced_by_fifo_or_symlink_is_refused_before_reading(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scratch"
            os.mkfifo(path)
            real_open = os.open

            def checked_open(name, flags):
                self.assertTrue(flags & os.O_NONBLOCK)  # never let a regression hang this test
                self.assertTrue(flags & os.O_NOFOLLOW)
                return real_open(name, flags)

            with mock.patch.object(os.path, "isfile", return_value=True), mock.patch.object(os, "open", checked_open):
                self.assertTrue(review._leaves_refs(str(path)))
                path.unlink()
                path.symlink_to("missing")
                with self.assertRaises(OSError) as error:
                    review._leaves_refs(str(path))
                self.assertEqual(error.exception.errno, errno.ELOOP)

    def test_a_windows_junction_counts_as_a_link(self) -> None:
        for tag, expected in ((0xA0000003, True), (0, False)):
            found = mock.Mock(st_mode=stat.S_IFDIR, st_reparse_tag=tag)
            with mock.patch.object(review.os, "lstat", return_value=found):
                self.assertEqual(review._is_link("folder"), expected)

    @unittest.skipUnless(os.name == "nt", "Windows directory junctions")
    def test_a_real_windows_junction_counts_as_a_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "objects").mkdir()
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", "junction", "objects"], cwd=root, check=True)
            self.assertTrue(os.path.samefile(root / "junction", root / "objects"))
            self.assertTrue(review._is_link(str(root / "junction")))
            self.assertFalse(review._is_link(str(root / "objects")))

    def test_a_backlink_naming_another_checkout_is_refused_even_if_it_looks_like_a_git_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = base / "store.git"
            (store / "objects").mkdir(parents=True)
            (store / "refs").mkdir()
            (store / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (store / "config").write_text("[core]\n", encoding="utf-8")
            (store / "gitdir").write_text(f"{base / 'elsewhere' / '.git'}\n", encoding="utf-8")
            checkout = base / "checkout"
            checkout.mkdir()
            (checkout / ".git").write_text(f"gitdir: {store}\n", encoding="utf-8")
            self.assertIsNone(review.git_common_dir(checkout, base))
            self.assertTrue(review.linked_metadata_is_broken(checkout, base))

    def test_linked_worktree_whose_common_directory_is_not_a_repository_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            main_git = base / "main" / ".git"
            admin = main_git / "worktrees" / "wt"
            admin.mkdir(parents=True)
            (admin / "commondir").write_text("../..\n", encoding="utf-8")
            wt = base / "wt"
            wt.mkdir()
            (wt / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
            (admin / "gitdir").write_text(f"{wt / '.git'}\n", encoding="utf-8")
            (admin / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            # The common directory has no HEAD and no objects yet.
            self.assertIsNone(review.git_common_dir(wt, base))
            self.assertTrue(review.linked_metadata_is_broken(wt, base))
            (main_git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (main_git / "objects").mkdir()
            self.assertEqual(review.git_common_dir(wt, base), main_git.resolve())

    def test_a_backlink_that_is_not_utf8_is_a_broken_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            gitdir = base / "gd"
            gitdir.mkdir()
            (base / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
            (gitdir / "gitdir").write_bytes(b"\xff\xfe not utf-8")
            self.assertIsNone(review.git_common_dir(base, base))
            self.assertTrue(review.linked_metadata_is_broken(base, base))

    def test_git_metadata_presence_checks_the_ordinary_structure_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            linked = base / "linked"
            linked.mkdir()
            (linked / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
            self.assertFalse(review._git_metadata_present(linked))  # a .git file never counts as an ordinary structure
            ordinary = base / "ordinary"
            (ordinary / ".git" / "objects").mkdir(parents=True)
            (ordinary / ".git" / "refs").mkdir()
            (ordinary / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            self.assertTrue(review._git_metadata_present(ordinary))
            empty = base / "empty"
            (empty / ".git").mkdir(parents=True)
            self.assertFalse(review._git_metadata_present(empty))

    def test_a_backlink_with_an_embedded_nul_is_a_broken_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            gitdir = base / "gd"
            gitdir.mkdir()
            (base / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
            (gitdir / "gitdir").write_text("bad\x00path\n", encoding="utf-8")
            (gitdir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            self.assertIsNone(review.git_common_dir(base, base))
            self.assertTrue(review.linked_metadata_is_broken(base, base))

    def test_a_linked_admin_directory_without_its_head_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            main_git = base / "main" / ".git"
            admin = main_git / "worktrees" / "wt"
            admin.mkdir(parents=True)
            (main_git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (main_git / "objects").mkdir()
            (admin / "commondir").write_text("../..\n", encoding="utf-8")
            wt = base / "wt"
            wt.mkdir()
            (wt / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
            (admin / "gitdir").write_text(f"{wt / '.git'}\n", encoding="utf-8")
            (admin / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            self.assertEqual(review.git_common_dir(wt, base), main_git.resolve())
            (admin / "HEAD").unlink()  # admin HEAD absent: Git could not use this worktree
            self.assertIsNone(review.git_common_dir(wt, base))
            self.assertFalse(review.admit_metadata(wt, base).usable)

    def test_not_a_linked_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self.assertIsNone(review.git_common_dir(base, base))  # no .git at all
            (base / ".git").write_text("something else\n", encoding="utf-8")
            self.assertIsNone(review.git_common_dir(base, base))

    def test_file_count_for_uncommitted_and_for_a_base(self) -> None:
        with (
            mock.patch.object(review, "_git", return_value="a" * 40),
            mock.patch.object(review, "_git_names", return_value=[b" M a", b"?? b"]),
        ):
            self.assertEqual(review.changed_file_count(Path("."), ["--uncommitted"]), 2)
            self.assertEqual(review.changed_file_count(Path("."), ["--base", "main"]), 2)
            self.assertEqual(review.changed_file_count(Path("."), ["--base=main"]), 2)
        with mock.patch.object(review, "_git", return_value=None):
            self.assertIsNone(review.changed_file_count(Path("."), ["--base", "x"]))
        with mock.patch.object(review.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(review.changed_file_count(Path("."), ["--uncommitted"]))
        self.assertIsNone(review.changed_file_count(Path("."), ["--dir", "src"]))
        self.assertIsNone(review.changed_file_count(Path("."), ["--dir", "gone", "--uncommitted"]))

    def test_git_helper_returns_none_on_failure_or_missing_git(self) -> None:
        with mock.patch.object(review.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(review._git(Path("."), "status"))
        failed = subprocess.CalledProcessError(1, "git")
        with mock.patch.object(review.subprocess, "run", side_effect=failed):
            self.assertIsNone(review._git(Path("."), "status"))

    def test_current_branch_defaults_to_head_when_detached(self) -> None:
        with mock.patch.object(review, "_git", return_value=None):
            self.assertEqual(review.current_branch(Path(".")), "UNKNOWN")
        with mock.patch.object(review, "_git", return_value="main"):
            self.assertEqual(review.current_branch(Path(".")), "main")


class WaitForSlotTests(unittest.TestCase):
    def test_queue_heartbeat_preserves_wait_time_and_cancel_marker(self) -> None:
        ws = Workspace(self, limit=1)
        old = 1_700_000_000
        now = old + state.RUNNING_STALE_SECONDS + 60
        seen = []

        def poll(_seconds: float) -> None:
            record = ws.state.running_info("rid-heartbeat")
            seen.append(record)
            if len(seen) == 2:
                self.assertEqual(ws.state.list_running(now=now), [{**record, "started_epoch": old}])
                ws.state.request_cancel("rid-heartbeat")

        with (
            mock.patch.object(ws.state, "window_stamps", return_value=[old]),
            mock.patch.object(review, "utc_iso", side_effect=[utc_iso(old), utc_iso(old), utc_iso(now), utc_iso(now)]),
            mock.patch.object(review.time, "sleep", side_effect=poll),
            self.assertRaises(review.WaitCancelledError),
        ):
            review._wait_for_slot(ws.state, "team-a", 1, "rid-heartbeat", "projects/app", "main")
        self.assertEqual([row["started_at_utc"] for row in seen], [utc_iso(old)] * 2)
        self.assertIsNone(ws.state.running_info("rid-heartbeat"))
        self.assertFalse(ws.state.cancel_requested("rid-heartbeat"))

    def test_interrupt_while_waiting_clears_the_queued_entry(self) -> None:
        ws = Workspace(self, limit=1)
        ws.stamp("team-a", 1)
        with mock.patch.object(review.time, "sleep", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                review._wait_for_slot(ws.state, "team-a", 1, "rid-q", "projects/app", "main")
        self.assertIsNone(ws.state.running_info("rid-q"))

    def test_other_errors_while_waiting_also_clear_the_entry(self) -> None:
        ws = Workspace(self, limit=1)
        ws.stamp("team-a", 1)
        with mock.patch.object(review.time, "sleep", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                review._wait_for_slot(ws.state, "team-a", 1, "rid-r", "projects/app", "main")
        self.assertIsNone(ws.state.running_info("rid-r"))

    def test_error_before_announcing_leaves_nothing_behind(self) -> None:
        ws = Workspace(self, limit=1)
        with mock.patch.object(ws.state, "window_stamps", side_effect=RuntimeError("io")):
            with self.assertRaises(RuntimeError):
                review._wait_for_slot(ws.state, "team-a", 1, "rid-s", "projects/app", "main")


class RunReviewBranchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.source = self.ws.base / "image"
        self.source.mkdir()
        (self.source / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")

    def call(self, **overrides) -> int:
        kwargs = dict(
            repo_arg=str(self.ws.root / "projects/app"),
            profile_override=None,
            wait=False,
            dry_run=False,
            max_files=150,
            review_args=[],
            docker_context=None,
            source_dir=self.source,
        )
        kwargs.update(overrides)
        return review.run_review(self.ws.config(), self.ws.state, **kwargs)

    def test_preflight_refuses_a_repository_with_no_commits(self) -> None:
        with mock.patch.object(docker, "build_image"), mock.patch.object(review, "_git", return_value=None):
            with self.assertRaisesRegex(ConfigError, "preflight"):
                self.call(preflight=True)

    def test_wait_then_keyboard_interrupt_returns_interrupted(self) -> None:
        self.ws.stamp("team-a", 2)
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(review, "_wait_for_slot", side_effect=KeyboardInterrupt),
        ):
            self.assertEqual(self.call(wait=True), review.EXIT_INTERRUPTED)

    def test_wait_refreshes_the_branch_before_the_container_starts(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0),
            mock.patch.object(review, "_wait_for_slot"),
            mock.patch.object(review, "current_branch", side_effect=["main", "feature"]),
        ):
            self.call(wait=True)
        self.assertEqual(self.ws.state.read_runs()[-1]["branch"], "feature")

    def test_base_is_checked_in_the_selected_worktree_before_and_after_waiting(self) -> None:
        nested = (self.ws.root / "projects/app/nested").resolve()
        nested.mkdir()
        base_checks = []

        def git(path: Path, *args: str) -> str | None:
            if args[:2] == ("rev-parse", "--verify") and "^{commit}" in args[-1]:
                base_checks.append(path)
                return "" if path == nested else None
            return "main"

        with (
            mock.patch.object(review, "admit_metadata", return_value=review.MetadataAdmission(True, None)),
            mock.patch.object(review, "_git", side_effect=git),
            mock.patch.object(review, "changed_file_count", return_value=None),
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0),
            mock.patch.object(review, "_wait_for_slot"),
        ):
            for args in (["--dir", "nested"], ["--dir=/repo/nested"]):
                self.assertEqual(self.call(wait=True, review_args=[*args, "--base-commit", "1234567"]), 0)
        self.assertEqual(base_checks, [nested] * 6)

    def test_directory_outside_the_mount_or_missing_is_refused(self) -> None:
        with mock.patch.object(docker, "build_image") as build_image:
            for directory in ("/outside", "../outside", "missing"):
                with self.subTest(directory=directory), self.assertRaisesRegex(ConfigError, "mounted repository"):
                    self.call(review_args=["--dir", directory, "--base", "main"])
        build_image.assert_not_called()

    def test_a_base_deleted_while_waiting_is_refused_before_any_container(self) -> None:
        def wait_and_lose_the_base(state, profile, limit, request_id, rel, branch, cancellation):
            state.mark_running(request_id, {"profile": profile, "status": "waiting", "pid": 1})

        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container") as run,
            mock.patch.object(review, "_wait_for_slot", side_effect=wait_and_lose_the_base),
            mock.patch.object(review, "base_problem", side_effect=[None, "base branch 'release' is gone."]),
        ):
            with self.assertRaisesRegex(ConfigError, "is gone"):
                self.call(wait=True, review_args=["--base", "release"])
        run.assert_not_called()
        self.assertEqual(self.ws.state.list_running(), [])
        self.assertEqual(self.ws.state.read_runs(), [])

    def test_a_queued_review_cancelled_from_outside_is_dropped_without_a_container(self) -> None:
        rid = "20261201T120000Z-7-7"
        self.ws.stamp("team-a", 2)
        self.ws.state.request_cancel(rid)
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container") as run,
            mock.patch.object(review, "make_request_id", return_value=rid),
            mock.patch("sys.stderr"),
        ):
            rc = self.call(wait=True)
        self.assertEqual(rc, review.EXIT_INTERRUPTED)
        run.assert_not_called()
        self.assertEqual(self.ws.state.list_running(), [])
        self.assertFalse(self.ws.state.cancel_requested(rid))

    def test_a_cancel_that_arrives_as_a_slot_opens_is_honoured_before_the_container(self) -> None:
        rid = "20261201T120000Z-8-8"
        self.ws.state.request_cancel(rid)  # the slot is free, so the wait loop never runs
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container") as run,
            mock.patch.object(review, "make_request_id", return_value=rid),
            mock.patch("sys.stderr"),
        ):
            rc = self.call(wait=True)
        self.assertEqual(rc, review.EXIT_INTERRUPTED)
        run.assert_not_called()
        self.assertFalse(self.ws.state.cancel_requested(rid))

    def test_a_stop_accepted_during_the_git_checks_is_honoured_before_the_container(self) -> None:
        rid = "20261201T120000Z-9-9"
        checks: list[object] = []

        def base_check_then_stop(repo, args):
            checks.append(repo)
            if len(checks) == 2:  # the check after the wait runs while the entry still says waiting
                self.ws.state.request_cancel(rid)
            return None

        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container") as run,
            mock.patch.object(review, "make_request_id", return_value=rid),
            mock.patch.object(review, "base_problem", side_effect=base_check_then_stop),
            mock.patch("sys.stderr"),
        ):
            rc = self.call(wait=True)
        self.assertEqual(rc, review.EXIT_INTERRUPTED)
        run.assert_not_called()
        self.assertEqual(self.ws.state.list_running(), [])
        self.assertFalse(self.ws.state.cancel_requested(rid))

    def test_a_capture_failure_that_docker_cannot_stop_is_reported(self) -> None:
        def failing_run(cmd, log_path=None, on_abort=None):
            on_abort()
            raise OSError("pipe broke")

        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", side_effect=failing_run),
            mock.patch.object(docker, "stop_container", return_value=False),
            mock.patch("sys.stderr") as err,
        ):
            rc = self.call()
        self.assertEqual(rc, 1)
        text = "".join(str(c.args[0]) for c in err.write.call_args_list if c.args)
        self.assertIn("has not confirmed", text)

    def test_interrupt_during_the_container_stops_it_and_records_interrupted(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", side_effect=KeyboardInterrupt),
            mock.patch.object(docker, "stop_container") as stop,
        ):
            rc = self.call()
        self.assertEqual(rc, review.EXIT_INTERRUPTED)
        stop.assert_called_once()
        self.assertEqual(self.ws.state.read_runs()[-1]["result"], "interrupted")

    def test_interrupt_whose_stop_docker_does_not_confirm_says_how_to_stop_it(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", side_effect=KeyboardInterrupt),
            mock.patch.object(docker, "stop_container", return_value=False),
            mock.patch("sys.stderr") as err,
        ):
            rc = self.call()
        self.assertEqual(rc, review.EXIT_INTERRUPTED)
        text = "".join(str(c.args[0]) for c in err.write.call_args_list if c.args)
        self.assertIn("has not confirmed", text)
        self.assertRegex(text, r"stop\W+fluffle-")
        self.assertEqual(self.ws.state.read_runs()[-1]["result"], "interrupted")

    def test_dashboard_request_id_correlates_the_container_and_history(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0) as run_container,
        ):
            self.assertEqual(self.call(request_id="launch-1"), 0)
        self.assertIn("REQUEST_ID=launch-1", run_container.call_args.args[0])
        self.assertEqual(self.ws.state.read_runs()[-1]["request_id"], "launch-1")

    def test_invalid_dashboard_request_id_is_rejected_before_launch(self) -> None:
        with (
            mock.patch.object(docker, "build_image") as build_image,
            self.assertRaisesRegex(ConfigError, "Invalid dashboard request ID"),
        ):
            self.call(request_id="../bad")
        build_image.assert_not_called()

    def test_history_prefers_the_checkout_observed_in_the_container(self) -> None:
        def run(_cmd, *, log_path, on_abort) -> int:
            log_path.write_text("Admitted: 1/5 reviews this hour.\nReview checkout: feature\n", encoding="utf-8")
            return 0

        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", side_effect=run),
            mock.patch.object(review, "current_branch", return_value="main"),
        ):
            self.assertEqual(self.call(), 0)
        self.assertEqual(self.ws.state.read_runs()[-1]["branch"], "feature")

    def test_old_runner_output_keeps_the_host_checkout_label(self) -> None:
        log = self.ws.base / "old-runner.log"
        log.write_text("Admitted: 1/5 reviews this hour.\n", encoding="utf-8")
        self.assertEqual(review._runner_metadata(log), {})

    def test_failure_is_recorded_as_failure(self) -> None:
        with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container", return_value=3):
            self.assertEqual(self.call(), 3)
        self.assertEqual(self.ws.state.read_runs()[-1]["result"], "failure")

    def test_a_live_log_failure_is_recorded_as_a_failure(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", side_effect=OSError("unwritable")),
            mock.patch("sys.stderr"),
        ):
            self.assertEqual(self.call(), 1)
        self.assertEqual(self.ws.state.read_runs()[-1]["result"], "failure")

    def test_success_with_a_report_records_the_report_path(self) -> None:
        with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container", return_value=0):
            with mock.patch.object(review, "make_request_id", return_value="20261201T120000Z-9-9"):
                self.ws.state.review_dir("team-a").mkdir(parents=True, exist_ok=True)
                (self.ws.state.review_dir("team-a") / "20261201T120000Z-9-9.txt").write_text("ok\n", encoding="utf-8")
                self.assertEqual(self.call(), 0)
        row = self.ws.state.read_runs()[-1]
        self.assertEqual(row["result"], "success")
        self.assertTrue(row["output_path"].endswith("20261201T120000Z-9-9.txt"))

    def test_agent_completion_updates_history_and_preserves_the_provider_exit(self) -> None:
        cases = [
            ('{"type":"complete","status":"review_completed"}', 0, "success", 0),
            ('{"type":"complete","status":"review_completed","outcome":"failed"}', 0, "incomplete", 1),
            ('{"type":"complete","status":"review_completed","unreviewedFileCount":1}', 1, "incomplete", 1),
            ('{"type":"complete","status":"review_completed","gate":{"status":"incomplete"}}', 1, "incomplete", 1),
            ('{"type":"complete","status":"review_completed","gate":{"status":"blocked"}}', 2, "blocked", 2),
            ('{"type":"complete","status":"review_completed","gate":{"status":"blocked"}}', 0, "blocked", 1),
            ('{"type":"complete","status":"review_completed"}', 1, "failure", 1),
            ('{"type":"complete","status":"review_skipped"}', 0, "skipped", 0),
            ('{"type":"complete","status":"review_completed","reused":true}', 0, "reused", 0),
            ('{"type":"finding"}', 0, "incomplete", 1),
        ]
        for event, exit_code, result, expected_exit in cases:

            def run_container(_command, *, log_path, on_abort, event=event, exit_code=exit_code):
                log_path.write_text("wrapper output\n{broken json}\n" + event + "\n", encoding="utf-8")
                return exit_code

            with (
                self.subTest(event=event),
                mock.patch.object(docker, "build_image"),
                mock.patch.object(docker, "run_container", side_effect=run_container),
            ):
                self.assertEqual(self.call(review_args=["--agent"]), expected_exit)
                row = self.ws.state.read_runs()[-1]
                self.assertEqual(row["result"], result)
                self.assertEqual(row["exit_code"], str(exit_code))

    def test_batch_poll_can_finish_without_cancelling(self) -> None:
        cancellation = mock.Mock()
        cancellation.wait.return_value = False
        review._poll_for_slot(cancellation)
        cancellation.wait.assert_called_once_with(review.WAIT_POLL_SECONDS)

    def test_batch_reports_unconfirmed_active_stop(self) -> None:
        cancellation = mock.Mock()
        cancellation.is_set.side_effect = [False, True]

        def cancelled(_command, *, log_path, on_abort, cancellation):
            on_abort()
            return 143

        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", side_effect=cancelled),
            mock.patch.object(docker, "stop_container", return_value=False),
            mock.patch("sys.stderr"),
        ):
            self.assertEqual(self.call(cancellation=cancellation), 130)

    def test_agent_run_records_runner_scope_timing_and_coverage(self) -> None:
        head = "a" * 40
        base = "b" * 40

        def run_container(_command, *, log_path, on_abort):
            account = self.ws.state.review_dir("team-a") / ".evidence-1.account"
            account.write_text("Account      : Alice Example (alice@example.com)\n", encoding="utf-8")
            log_path.write_text(
                f"Review CLI version: 0.9.7\nReview head: {head}\nReview checkout: topic\n"
                f'{{"type":"review_context","reviewType":"committed","baseBranch":"main","baseCommit":"{base}"}}\n'
                '{"type":"complete","status":"review_completed","outcome":"completed","reused":false,'
                '"reviewedFiles":["one","two"],"unreviewedFileCount":0,"gate":{"status":"passed"},'
                '"persistence":{"status":"saved"}}\n',
                encoding="utf-8",
            )
            return 0

        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", side_effect=run_container),
            mock.patch.object(review, "admit_metadata", return_value=review.MetadataAdmission(True, None)),
            mock.patch.object(review, "_git", return_value=base),
        ):
            self.assertEqual(
                self.call(
                    request_id="evidence-1",
                    review_args=["--base-commit", base, "-t", "committed", "--agent"],
                ),
                0,
            )
        evidence = self.ws.state.read_evidence("evidence-1")
        self.assertEqual(evidence["provider"], "coderabbit")
        self.assertEqual(
            evidence["reviewer_identity"], {"account": "alice@example.com", "source": "coderabbit auth status"}
        )
        self.assertFalse((self.ws.state.review_dir("team-a") / ".evidence-1.account").exists())
        self.assertEqual(evidence["cli_version"], "0.9.7")
        self.assertEqual(evidence["head_commit"], head)
        self.assertEqual(evidence["requested_base_commit"], base)
        self.assertEqual(evidence["requested_scope"], {"base_commit": base, "type": "committed", "agent": True})
        self.assertEqual(evidence["replay_args"], ["--base-commit", base, "-t", "committed", "--agent"])
        self.assertNotIn("synthetic", json.dumps(evidence["replay_args"]))
        self.assertEqual(evidence["mode"], "agent")
        self.assertEqual(evidence["review_type"], "committed")
        self.assertEqual(evidence["reported_base_branch"], "main")
        self.assertEqual(evidence["reported_base_commit"], base)
        self.assertEqual((evidence["reviewed_files"], evidence["unreviewed_files"]), (2, 0))
        self.assertEqual((evidence["gate_status"], evidence["persistence_status"]), ("passed", "saved"))
        self.assertFalse(evidence["reused"])
        self.assertGreaterEqual(evidence["duration_seconds"], 0)

    def test_oversized_replay_scope_is_omitted_from_evidence(self) -> None:
        with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container", return_value=0):
            self.assertEqual(self.call(request_id="large-scope", review_args=["--type", "committed"] * 17), 0)
        self.assertNotIn("replay_args", self.ws.state.read_evidence("large-scope"))

    def test_reused_run_id_does_not_read_a_stale_account(self) -> None:
        account_path = self.ws.state.review_dir("team-a") / ".stale-account.account"
        with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container", return_value=0):
            account_path.write_text("Account: alice@example.com\n", encoding="utf-8")
            self.assertEqual(self.call(request_id="stale-account"), 0)
            self.assertFalse(account_path.exists())
            self.assertNotIn("reviewer_identity", self.ws.state.read_evidence("stale-account"))
            account_path.mkdir()
            self.assertEqual(self.call(request_id="stale-account"), 0)
            self.assertNotIn("reviewer_identity", self.ws.state.read_evidence("stale-account"))

    @unittest.skipIf(os.name == "nt", "links on Windows need extra rights")
    def test_evidence_never_comes_from_a_link_a_container_left(self) -> None:
        other = self.ws.base / "other-account"
        other.write_text("Account: private@example.com\n", encoding="utf-8")
        events = self.ws.base / "other-report"
        events.write_text('{"type": "complete", "status": "review_completed"}\n', encoding="utf-8")
        reports = self.ws.state.review_dir("team-a")

        def leave_links(*_args: object, **_kwargs: object) -> int:
            (reports / ".linked.account").symlink_to(other)
            (reports / "linked.txt").symlink_to(events)
            return 0

        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", side_effect=leave_links),
            mock.patch.object(review, "_agent_events", wraps=review._agent_events) as read,
        ):
            self.call(request_id="linked", review_args=["--agent"])
        self.assertNotIn("reviewer_identity", self.ws.state.read_evidence("linked"))
        self.assertEqual(self.ws.state.read_runs()[-1]["output_path"], "")
        self.assertEqual(read.call_args.args, (self.ws.state.retained_log("linked"),))
        self.assertEqual(review._agent_events(reports / "linked.txt"), ({}, {}))
        self.assertEqual(review.rate_limit_details(reports / "linked.txt"), (None, None))

    def test_ignores_an_invalid_account_sidecar(self) -> None:
        sidecar = self.ws.state.review_dir("team-a") / ".example.account"
        sidecar.write_text("Account: extra fields\n", encoding="utf-8")
        self.assertIsNone(review._review_account(sidecar))
        self.assertFalse(sidecar.exists())
        self.assertNotIn("reported_base_commit", review._provider_evidence({"baseCommit": "invalid"}, {}))
        sidecar.write_text("not a status field\n", encoding="utf-8")
        self.assertIsNone(review._review_account(sidecar))
        sidecar.write_text("Account: alice-example\n", encoding="utf-8")
        self.assertEqual(review._review_account(sidecar), "alice-example")
        sidecar.write_text("Account: team'lead@example.com\n", encoding="utf-8")
        self.assertEqual(review._review_account(sidecar), "team'lead@example.com")

    def test_requested_scope_records_only_review_options(self) -> None:
        repo = self.ws.root / "projects/app"
        base = "a" * 40
        with mock.patch.object(review, "_git", side_effect=[None, base]) as git:
            scope, resolved = review._review_scope(
                repo, ["--base=main", "--dir", ".", "--uncommitted", "--include-untracked", "--api-key=synthetic"]
            )
        self.assertEqual(scope, {"base": "main", "dir": ".", "uncommitted": True, "include_untracked": True})
        self.assertEqual(resolved, base)
        self.assertIn("origin/main^{commit}", git.call_args.args)
        self.assertEqual(
            review.safe_replay_args(["--base", "main", "--dir", "src", "--agent", "--api-key", "private", "--wait"]),
            ["--base", "main", "--dir", "src", "--agent"],
        )
        self.assertEqual(review.safe_replay_args(["--base", "--output=/outside"]), [])
        self.assertEqual(review.safe_replay_args(["--base=--output=/outside"]), [])
        self.assertEqual(review.replay_evidence(["--agent"] * 32), ["--agent"] * 32)
        self.assertIsNone(review.replay_evidence(["--agent"] * 33))
        self.assertEqual(review.safe_replay_args(["--base=", "--dir", "--agent"]), ["--agent"])
        self.assertEqual(review.safe_replay_args(["--dir", "--base"]), [])
        self.assertEqual(review.safe_replay_args(["--dir", "\0"]), [])
        self.assertEqual(review.safe_replay_args(["--base=main"]), ["--base", "main"])
        self.assertEqual(review.safe_replay_args(["--dir", "-src"]), ["--dir=-src"])
        self.assertEqual(review.safe_replay_args(["-t", "-committed"]), ["--type=-committed"])
        self.assertEqual(review.safe_replay_args(["-t-committed"]), ["--type=-committed"])
        self.assertEqual(review.safe_replay_args(["-tuncommitted\0", "-t="]), [])
        with mock.patch.object(review, "_git", return_value=base) as git:
            self.assertEqual(review._review_scope(repo, ["--base", "main"])[1], base)
            git.assert_called_once_with(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", "main^{commit}")

    def test_a_type_attached_to_its_short_option_is_the_same_scope(self) -> None:
        repo = self.ws.root / "projects/app"
        for scope in ("committed", "uncommitted"):
            attached, separate = [f"-t{scope}", "--agent"], ["-t", scope, "--agent"]
            with self.subTest(scope=scope):
                self.assertEqual(review.safe_replay_args(attached), separate)
                # The dashboard starts only a scope that this function returns unchanged.
                self.assertEqual(review.safe_replay_args(separate), separate)
                self.assertEqual(review._review_scope(repo, attached), ({"type": scope, "agent": True}, None))
                self.assertEqual(review._estimate_scope(attached), separate)
        with mock.patch.object(review, "_git_names", return_value=[b" M a"]) as names:
            self.assertEqual(review.changed_file_count(repo, ["-tuncommitted"]), 1)
        self.assertEqual(names.call_args.args[1], "status")

    def test_option_shaped_base_is_never_passed_to_git_diff(self) -> None:
        with mock.patch.object(review, "_git", return_value=None) as git:
            self.assertIsNone(review.changed_file_count(Path("."), ["--base", "--output=/outside"]))
        self.assertEqual(git.call_count, 2)
        self.assertTrue(all("diff" not in call.args for call in git.call_args_list))
        self.assertTrue(all("--end-of-options" in call.args for call in git.call_args_list))

    def test_option_shaped_base_cannot_write_outside_the_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            repo = parent / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "--quiet"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "alice-example"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "alice@example.com"], check=True)
            (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "tracked.txt"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "--quiet", "-m", "baseline"], check=True)
            outside = parent / "outside.txt"
            self.assertIsNone(review.changed_file_count(repo, ["--base", f"--output={outside}"]))
            self.assertFalse(outside.exists())

    def test_a_directory_that_disappears_while_waiting_is_a_base_problem(self) -> None:
        problem = review.base_problem(self.ws.root / "projects/app", ["--dir", "gone", "--base", "main"])
        self.assertIn("Review directory 'gone' does not exist", problem)

    def test_requested_base_commit_uses_the_selected_nested_directory(self) -> None:
        repo = (self.ws.root / "projects/app").resolve()
        nested = repo / "nested"
        nested.mkdir()
        outer_commit = "a" * 40
        nested_commit = "b" * 40

        def resolve(path: Path, *args: str) -> str | None:
            if args == ("rev-parse", "--verify", "--quiet", "--end-of-options", "main^{commit}"):
                return nested_commit if path == nested else outer_commit
            return None

        with mock.patch.object(review, "_git", side_effect=resolve):
            self.assertIsNone(review.base_problem(repo, ["--dir", "nested", "--base", "main"]))
            scope, resolved = review._review_scope(repo, ["--dir", "nested", "--base", "main"])

        self.assertEqual(scope, {"dir": "nested", "base": "main"})
        self.assertEqual(resolved, nested_commit)
        self.assertNotEqual(resolved, outer_commit)

    def test_requested_scope_keeps_directory_if_it_is_unavailable(self) -> None:
        repo = self.ws.root / "projects/app"
        self.assertEqual(review._review_scope(repo, ["--dir", "missing"]), ({"dir": "missing"}, None))

    def test_confirmed_dashboard_stop_records_interruption_and_raw_exit(self) -> None:
        def stopped(_cmd, **_kwargs):
            self.ws.state.request_cancel("stop-1")
            return 143

        with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container", side_effect=stopped):
            self.assertEqual(self.call(request_id="stop-1"), review.EXIT_INTERRUPTED)
        row = self.ws.state.read_runs()[-1]
        self.assertEqual((row["result"], row["exit_code"]), ("interrupted", "143"))
        self.assertFalse(self.ws.state.cancel_requested("stop-1"))

    def test_docker_launch_error_clears_live_state(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", side_effect=docker.DockerError("offline")),
            self.assertRaisesRegex(docker.DockerError, "offline"),
        ):
            self.call(request_id="failed-launch")
        self.assertIsNone(self.ws.state.running_info("failed-launch"))

    def test_saved_agent_report_can_succeed_with_a_persistence_warning(self) -> None:
        rid = "agent-report"
        report = self.ws.state.review_dir("team-a") / f"{rid}.txt"
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0),
            mock.patch.object(review, "make_request_id", return_value=rid),
            mock.patch("sys.stderr") as error,
        ):
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(
                '{"type":"complete","status":"review_completed","persistence":{"status":"failed"}}\n',
                encoding="utf-8",
            )
            self.assertEqual(self.call(review_args=["--agent"]), 0)
        self.assertEqual(self.ws.state.read_runs()[-1]["result"], "success")
        self.assertTrue(
            any("could not save its local review state" in str(call) for call in error.write.call_args_list)
        )

    def test_agent_auxiliary_commands_keep_the_original_exit_behavior(self) -> None:
        with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container", return_value=0):
            for subcommand in ("findings", "--usage", "--show-prompts"):
                with self.subTest(subcommand=subcommand):
                    self.assertEqual(self.call(review_args=[subcommand, "--agent"]), 0)
                    self.assertEqual(self.ws.state.read_runs()[-1]["result"], "success")

    def test_missing_agent_output_is_incomplete(self) -> None:
        with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container", return_value=0):
            self.assertEqual(self.call(review_args=["--agent"]), 1)
        self.assertEqual(self.ws.state.read_runs()[-1]["result"], "incomplete")

    def test_scope_warning_is_printed_for_a_large_scope(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0),
            mock.patch.object(review, "changed_file_count", return_value=500),
            mock.patch.object(review, "base_problem", return_value=None),
            mock.patch("sys.stderr") as err,
        ):
            self.call(review_args=["--base", "main"], max_files=150)
        self.assertTrue(any("500" in str(c.args[0]) for c in err.write.call_args_list if c.args))

    def test_profile_override_for_an_unmapped_repository(self) -> None:
        unmapped = self.ws.add_repo("projects/loose")
        with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container", return_value=0):
            rc = self.call(repo_arg=str(unmapped), profile_override="team-b")
        self.assertEqual(rc, 0)
        self.assertEqual(self.ws.state.read_runs()[-1]["profile"], "team-b")

    def test_profile_override_on_a_mapped_repository_runs_on_the_override_and_keeps_the_mapping(self) -> None:
        # projects/app is mapped to team-a. The override applies to this run only.
        with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container", return_value=0):
            rc = self.call(profile_override="team-b")
        self.assertEqual(rc, 0)
        self.assertEqual(self.ws.state.read_runs()[-1]["profile"], "team-b")
        self.assertEqual(self.ws.config().repos["projects/app"].profile, "team-a")
        self.assertEqual(self.ws.state.window_stamps("team-a"), [])

    def test_override_onto_a_full_profile_still_uses_the_selected_account(self) -> None:
        self.ws.state.ensure_profile("team-b")
        self.ws.stamp("team-b", 2)
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "run_container", return_value=0) as run_container,
        ):
            rc = self.call(profile_override="team-b")
        self.assertEqual(rc, 0)
        self.assertIn("FLUFFLE_ADVISORY_LIMIT=1", run_container.call_args.args[0])
        self.assertEqual(self.ws.state.read_runs()[-1]["profile"], "team-b")

    def test_a_container_quota_refusal_in_wait_mode_waits_again_and_records_one_run(self) -> None:
        # The host saw a free slot, but another review took it before the container's own check.
        account_path = self.ws.state.review_dir("team-a") / ".quota-retry.account"
        outcomes = iter((review.EXIT_QUOTA, 0))

        def run_attempt(*args, **kwargs):
            self.assertFalse(account_path.exists())
            outcome = next(outcomes)
            if outcome == review.EXIT_QUOTA:
                account_path.write_text("Account: alice@example.com\n", encoding="utf-8")
            return outcome

        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(review, "_wait_for_slot") as wait_for_slot,
            mock.patch.object(docker, "run_container", side_effect=run_attempt) as run_container,
            mock.patch.object(review.time, "sleep"),
            mock.patch("sys.stderr") as err,
        ):
            rc = self.call(wait=True, request_id="quota-retry")
        self.assertEqual(rc, 0)
        self.assertEqual(wait_for_slot.call_count, 2)
        self.assertEqual(run_container.call_count, 2)
        text = "".join(str(c.args[0]) for c in err.write.call_args_list if c.args)
        self.assertIn("Waiting again", text)
        runs = self.ws.state.read_runs()
        self.assertEqual([row["result"] for row in runs], ["success"])
        self.assertNotIn("reviewer_identity", self.ws.state.read_evidence("quota-retry"))

    def test_the_live_entry_stays_queued_during_the_pause_after_a_container_refusal(self) -> None:
        # During the pause the review must stay visible (Stop and the log keep working), as "waiting".
        seen_during_pause: list[list[str]] = []

        def pause(_seconds: float) -> None:
            seen_during_pause.append([info.get("status") for info in self.ws.state.list_running()])

        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(review, "_wait_for_slot"),
            mock.patch.object(docker, "run_container", side_effect=[review.EXIT_QUOTA, 0]),
            mock.patch.object(review, "time", wraps=review.time) as review_time,
        ):
            review_time.sleep.side_effect = pause
            rc = self.call(wait=True)
        self.assertEqual(rc, 0)
        self.assertEqual(seen_during_pause, [["waiting"]])
        self.assertEqual(self.ws.state.list_running(), [])

    def test_interrupt_during_quota_retry_clears_the_waiting_entry(self) -> None:
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(review, "_wait_for_slot"),
            mock.patch.object(docker, "run_container", return_value=review.EXIT_QUOTA) as run_container,
            # subprocess also uses time.sleep when waiting for a child on some platforms.
            mock.patch.object(review, "time", wraps=review.time, sleep=mock.Mock(side_effect=KeyboardInterrupt)),
        ):
            self.assertEqual(self.call(wait=True), review.EXIT_INTERRUPTED)
        run_container.assert_called_once()
        self.assertEqual(list(self.ws.state.running_dir().glob("*.json")), [])
        self.assertEqual(self.ws.state.read_runs(), [])

    def test_the_container_is_never_told_to_wait_itself(self) -> None:
        # The host does all the waiting, so the container's own check must answer at once.
        with (
            mock.patch.object(docker, "build_image"),
            mock.patch.object(review, "_wait_for_slot"),
            mock.patch.object(docker, "run_container", return_value=0) as run_container,
        ):
            self.call(wait=True)
        cmd = run_container.call_args.args[0]
        self.assertIn("WAIT_FOR_SLOT=0", cmd)
        self.assertNotIn("WAIT_FOR_SLOT=1", cmd)

    def test_select_repo_rejects_a_path_outside_the_root_and_a_non_git_folder(self) -> None:
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        (outside / ".git").mkdir()
        with self.assertRaisesRegex(ConfigError, "inside the configured root"):
            review.select_repo(self.ws.config(), str(outside), None)
        plain = self.ws.root / "plain"
        plain.mkdir()
        with self.assertRaisesRegex(ConfigError, "not a Git repository"):
            review.select_repo(self.ws.config(), str(plain), None)
        with self.assertRaisesRegex(ConfigError, "does not exist"):
            review.select_repo(self.ws.config(), str(self.ws.root / "nope"), None)


class OnboardEdgeTests(unittest.TestCase):
    def test_gh_missing_timeout_and_not_signed_in(self) -> None:
        with mock.patch.object(onboard.shutil, "which", return_value=None):
            with self.assertRaisesRegex(onboard.GhError, "not installed"):
                onboard._gh(["api"])
        with (
            mock.patch.object(onboard.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(onboard.subprocess, "run", side_effect=subprocess.TimeoutExpired("gh", 1)),
        ):
            with self.assertRaisesRegex(onboard.GhError, "did not answer"):
                onboard._gh(["api"])
        with (
            mock.patch.object(onboard.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(onboard.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "x")),
        ):
            with self.assertRaisesRegex(onboard.GhError, "not signed in"):
                onboard._gh(["api"])

    def test_gh_status_is_read_even_when_it_exits_non_zero(self) -> None:
        proc = subprocess.CompletedProcess([], 1, "", "Logged in to github.com account a (keyring)\n")
        with (
            mock.patch.object(onboard.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(onboard.subprocess, "run", return_value=proc),
        ):
            self.assertIn("account a", onboard._gh(["auth", "status"], merge_stderr=True))

    def test_identity_needs_an_account_name(self) -> None:
        with mock.patch.object(onboard, "_gh", return_value="  \n"):
            with self.assertRaisesRegex(onboard.GhError, "no account name"):
                onboard.gh_identity()

    def test_origin_slug_handles_missing_git_timeouts_and_no_remote(self) -> None:
        repo = Path(".")
        with mock.patch.object(onboard.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(onboard.origin_slug(repo))
        with mock.patch.object(onboard.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 1)):
            self.assertIsNone(onboard.origin_slug(repo))
        with mock.patch.object(onboard.subprocess, "run", return_value=subprocess.CompletedProcess([], 2, "", "")):
            self.assertIsNone(onboard.origin_slug(repo))
            self.assertIsNone(onboard.other_origin(repo))

    def test_ssh_host_resolution_paths(self) -> None:
        self.assertEqual(onboard.resolve_ssh_host("github.com"), "github.com")
        with mock.patch.object(onboard.shutil, "which", return_value=None):
            self.assertEqual(onboard.resolve_ssh_host("alias"), "alias")
        with (
            mock.patch.object(onboard.shutil, "which", return_value="/usr/bin/ssh"),
            mock.patch.object(onboard.subprocess, "run", side_effect=OSError),
        ):
            self.assertEqual(onboard.resolve_ssh_host("alias"), "alias")
        with (
            mock.patch.object(onboard.shutil, "which", return_value="/usr/bin/ssh"),
            mock.patch.object(onboard.subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh", 1)),
        ):
            self.assertEqual(onboard.resolve_ssh_host("alias"), "alias")
        with (
            mock.patch.object(onboard.shutil, "which", return_value="/usr/bin/ssh"),
            mock.patch.object(
                onboard.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, "user x\nhostname github.com\n", ""),
            ),
        ):
            self.assertEqual(onboard.resolve_ssh_host("alias"), "github.com")
        with (
            mock.patch.object(onboard.shutil, "which", return_value="/usr/bin/ssh"),
            mock.patch.object(
                onboard.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "user x\n", "")
            ),
        ):
            self.assertEqual(onboard.resolve_ssh_host("alias"), "alias")

    def test_parse_remote_refuses_non_matching_text(self) -> None:
        self.assertIsNone(onboard.parse_github_remote("not a url at all", resolve_host=lambda h: h))

    def test_cached_identity_refreshes_after_its_lifetime(self) -> None:
        onboard._IDENTITY_CACHE.update({"at": 0.0, "value": None})
        first = onboard.GhIdentity(login="a")
        with mock.patch.object(onboard, "gh_identity", return_value=first) as gh:
            self.assertIs(onboard.cached_identity(), first)
            self.assertIs(onboard.cached_identity(), first)
        self.assertEqual(gh.call_count, 1)
        second = onboard.GhIdentity(login="b")
        onboard._IDENTITY_CACHE["at"] = time.time() - onboard.IDENTITY_TTL_SECONDS - 1
        with mock.patch.object(onboard, "gh_identity", return_value=second):
            self.assertIs(onboard.cached_identity(), second)

    def test_resolve_repo_failure_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "app" / ".git").mkdir(parents=True)
            (root / "plain").mkdir()
            self.assertEqual(onboard.resolve_repo(root, "app", config_file=root / "config.toml"), root / "app")
            self.assertEqual(
                onboard.resolve_repo(root, str(root / "app"), config_file=root / "config.toml"), root / "app"
            )
            with self.assertRaisesRegex(ConfigError, "not a folder"):
                onboard.resolve_repo(root, "missing", config_file=root / "config.toml")
            with self.assertRaisesRegex(ConfigError, "not a Git repository"):
                onboard.resolve_repo(root, "plain", config_file=root / "config.toml")
            other = Path(tempfile.mkdtemp()).resolve()
            self.addCleanup(lambda: __import__("shutil").rmtree(other, ignore_errors=True))
            (other / ".git").mkdir()
            with self.assertRaisesRegex(ConfigError, "outside the root"):
                onboard.resolve_repo(root, str(other), config_file=root / "config.toml")
            (root / "cwdrepo" / ".git").mkdir(parents=True)
            self.assertEqual(
                onboard.resolve_repo(root, "cwdrepo", cwd=root, config_file=root / "config.toml"), root / "cwdrepo"
            )

    def test_contained_path_accepts_only_the_root_and_what_is_inside_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "code"
            root.mkdir()
            self.assertEqual(contained_path(root, root), root)
            self.assertEqual(contained_path(root, root / "a/../b"), root / "b")
            for outside in (root.parent, root.with_name("code-other"), root / "..", root / "../code-other/app"):
                with self.subTest(outside=outside):
                    self.assertIsNone(contained_path(root, outside))

    def test_owner_relation_is_none_for_a_stranger(self) -> None:
        self.assertIsNone(onboard.owner_relation("nobody", onboard.GhIdentity(login="me")))

    def test_create_config_writes_a_parsable_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "code"
            root.mkdir()
            conf = Path(tmp) / "nested" / "config.toml"
            onboard.create_config(conf, root)
            self.assertEqual(parse_config(conf).root, root.resolve())

    def test_add_mapping_restores_the_file_when_the_result_does_not_parse(self) -> None:
        ws = Workspace(self)
        before = ws.conf.read_text(encoding="utf-8")
        real_parse = onboard.parse_config

        def parse_then_break(path, *, text=None):
            if text and '"projects/brand-new"' in text:
                raise ConfigError("broken generated config")
            return real_parse(path, text=text)

        ws.add_repo("projects/brand-new")
        with mock.patch.object(onboard, "parse_config", side_effect=parse_then_break):
            with self.assertRaisesRegex(ConfigError, "broken generated config"):
                onboard.add_mapping(ws.conf, "team-a", 2, "projects/brand-new")
        self.assertEqual(ws.conf.read_text(encoding="utf-8"), before)

    def test_add_mapping_adds_a_newline_when_the_file_lacks_one(self) -> None:
        ws = Workspace(self)
        ws.conf.write_text(ws.conf.read_text(encoding="utf-8").rstrip("\n"), encoding="utf-8")
        ws.add_repo("projects/extra")
        onboard.add_mapping(ws.conf, "team-a", 2, "projects/extra")
        self.assertEqual(parse_config(ws.conf).repos["projects/extra"].profile, "team-a")


class DockerExtraTests(unittest.TestCase):
    def test_probe_status_handles_a_run_that_fails_to_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(docker, "_run_captured", side_effect=docker.DockerError("no docker")):
                with self.assertRaises(docker.DockerError):
                    docker.probe_status(None, "img", Path(tmp))

    def test_check_daemon_when_docker_is_missing(self) -> None:
        with mock.patch.object(docker.subprocess, "run", side_effect=FileNotFoundError):
            with self.assertRaises(docker.DockerError):
                docker.check_daemon(None)


if __name__ == "__main__":
    unittest.main()

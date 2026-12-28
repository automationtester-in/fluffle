"""The PII scanner. Fixtures are assembled at runtime so this file contains no personal data."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fluffle.gitenv import clean_git_environment

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_pii", ROOT / "scripts" / "check_pii.py")
assert _spec and _spec.loader
check_pii = importlib.util.module_from_spec(_spec)
sys.modules["check_pii"] = check_pii  # dataclasses looks the module up by name
_spec.loader.exec_module(check_pii)


class ScannerTests(unittest.TestCase):
    def kinds(self, text: str, denylist: list[str] | None = None) -> list[str]:
        return [f.check for f in check_pii.scan_text("sample.md", text, denylist or [])]

    def test_action_version_pins_are_not_email_addresses(self) -> None:
        self.assertEqual(self.kinds("      - uses: trufflesecurity/trufflehog@v3.100.1"), [])
        self.assertEqual(self.kinds("uses: owner/action@v1.2.3"), [])
        # A real address on a line that is not an action reference is still caught.
        self.assertEqual(self.kinds("contact: someone@acme-internal.io"), ["email-address"])

    def test_an_email_in_a_uses_value_is_not_exempt(self) -> None:
        self.assertEqual(self.kinds("uses: someone@acme-internal.io"), ["email-address"])
        self.assertEqual(self.kinds("uses: someone@acme-internal.io/x@v1"), ["email-address"])

    def test_an_address_after_an_action_pin_on_the_same_line_is_still_flagged(self) -> None:
        line = "- uses: owner/action@v1.2.3 # contact: someone@acme-internal.io"
        self.assertEqual(self.kinds(line), ["email-address"])

    def test_real_looking_email_is_flagged(self) -> None:
        text = "contact " + "dev" + "@" + "acme-internal.io"
        self.assertEqual(self.kinds(text), ["email-address"])

    def test_no_reply_role_addresses_pass(self) -> None:
        trailer = "Co-Authored-By: Assistant <" + "noreply" + "@" + "users.noreply.github.com>"
        self.assertEqual(self.kinds(trailer), [])
        self.assertEqual(self.kinds("noreply" + "@" + "vendor-mail.io"), ["email-address"])
        self.assertEqual(self.kinds("noreply-team" + "@" + "vendor-mail.io"), ["email-address"])

    def test_placeholder_email_domains_pass(self) -> None:
        self.assertEqual(self.kinds("send to dev@example.com or ops@example.org"), [])

    def test_home_paths_with_real_users_are_flagged(self) -> None:
        self.assertEqual(self.kinds("cd " + "/" + "Users" + "/" + "alice" + "/code"), ["home-path"])
        self.assertEqual(self.kinds("cd " + "/" + "home" + "/" + "bob" + "/src"), ["home-path"])

    def test_home_segment_inside_a_longer_path_is_not_a_home_directory(self) -> None:
        self.assertEqual(self.kinds("state under secrets/a/home/x is local"), [])

    def test_placeholder_home_paths_pass(self) -> None:
        self.assertEqual(self.kinds("cd /Users/you/code and /home/coderabbit/.local"), [])
        self.assertEqual(self.kinds("path /path/to/your/code"), [])

    def test_private_ip_is_flagged_but_documentation_ranges_pass(self) -> None:
        self.assertEqual(self.kinds("host 10.1.2.3"), ["ip-address"])
        self.assertEqual(self.kinds("loopback 127.0.0.1 and example 203.0.113.9 and 192.0.2.7"), [])

    def test_denylisted_terms_are_flagged_without_repeating_them(self) -> None:
        findings = check_pii.scan_text("notes.md", "the project is acme-corp", ["acme-corp"])
        self.assertEqual([f.check for f in findings], ["denylisted-term"])
        self.assertNotIn("acme-corp", findings[0].detail)

    def test_redaction_never_returns_the_full_value(self) -> None:
        self.assertEqual(check_pii.redact("abcdefgh"), "ab***h")
        self.assertEqual(check_pii.redact("abc"), "***")

    def test_state_and_credential_files_are_forbidden(self) -> None:
        for path in [
            ".secrets/team/home/x",
            ".data/team/.ledger",
            ".fluffle/state/data/team/.ledger",
            "profiles.conf",
            "config.toml",
            "backups/config.20261222T093015Z.toml",
            "backups/config.20261222T093015Z-2.toml",
            "backups/profiles.20261222T093015Z.conf",
            "backups/settings.20261222T093015Z.ini",
            "backups/settings.20261222T093015Z",
            "keys/id.pem",
            "runs.csv",
            ".coverage",
            ".coverage.host.pid1.x",
        ]:
            with self.subTest(path=path):
                self.assertIsNotNone(check_pii.forbidden_path(path))
        self.assertIsNone(check_pii.forbidden_path("src/fluffle/cli.py"))
        self.assertIsNone(check_pii.forbidden_path("config.example.toml"))

    def test_unavailable_explicit_denylist_is_an_environment_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            missing = str(Path(temp) / "missing")
            for args, env in ((["--denylist", missing], ""), ([], missing)):
                with (
                    self.subTest(args=args),
                    mock.patch.dict(os.environ, {"FLUFFLE_PII_DENYLIST": env}),
                    mock.patch.object(check_pii, "list_files", return_value=[]),
                    contextlib.redirect_stderr(io.StringIO()) as stderr,
                ):
                    self.assertEqual(check_pii.main(["--root", str(ROOT), *args]), 2)
                    self.assertIn("cannot read the PII denylist", stderr.getvalue())
                    self.assertNotIn(missing, stderr.getvalue())

    @unittest.skipUnless(subprocess.run(["git", "--version"], capture_output=True).returncode == 0, "Git is required")
    def test_history_scan_reads_export_ignored_blobs_removed_from_the_current_tree(self) -> None:
        clean = clean_git_environment()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, clean, clear=True):
            root = Path(tmp)
            subprocess.run(["git", "init", str(root)], check=True, capture_output=True)
            note = root / "README.md"
            note.write_text("Contact dev@acme-internal.io\n", encoding="utf-8")
            (root / ".gitattributes").write_text("README.md export-ignore\n", encoding="utf-8")
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Alice Example",
                "GIT_AUTHOR_EMAIL": "alice@example.com",
                "GIT_COMMITTER_NAME": "Alice Example",
                "GIT_COMMITTER_EMAIL": "alice@example.com",
            }
            subprocess.run(
                ["git", "-C", str(root), "add", "README.md", ".gitattributes"], check=True, env=env, capture_output=True
            )
            subprocess.run(
                ["git", "-C", str(root), "commit", "-m", "initial"], check=True, env=env, capture_output=True
            )
            subprocess.run(
                ["git", "-C", str(root), "commit", "--allow-empty", "-m", "same tree"],
                check=True,
                env=env,
                capture_output=True,
            )
            subprocess.run(["git", "-C", str(root), "rm", "README.md"], check=True, env=env, capture_output=True)
            subprocess.run(["git", "-C", str(root), "commit", "-m", "clean"], check=True, env=env, capture_output=True)

            with mock.patch.object(check_pii, "_git", wraps=check_pii._git) as git:
                findings, commits = check_pii.scan_history(root, [])

        self.assertEqual(commits, 3)
        matches = [f.path for f in findings if f.check == "email-address" and f.path.endswith("/README.md")]
        self.assertEqual(len(set(matches)), 2)
        reads = [call.args[0] for call in git.call_args_list if call.args[0][:2] == ["cat-file", "blob"]]
        self.assertEqual(len(reads), 2)  # the shared attributes and README blobs are read once each

    def test_history_identity_is_checked_against_the_denylist(self) -> None:
        clean = clean_git_environment()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, clean, clear=True):
            root = Path(tmp)
            subprocess.run(["git", "init", str(root)], check=True, capture_output=True)
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Acme-Corp Dev",
                "GIT_AUTHOR_EMAIL": "1234+dev@users.noreply.github.com",
                "GIT_COMMITTER_NAME": "Acme-Corp Dev",
                "GIT_COMMITTER_EMAIL": "1234+dev@users.noreply.github.com",
            }
            subprocess.run(
                ["git", "-C", str(root), "commit", "--allow-empty", "-m", "clean message"],
                check=True,
                env=env,
                capture_output=True,
            )
            findings, _ = check_pii.scan_history(root, ["acme-corp"])
        identity = [f for f in findings if f.path.endswith("/commit-identity")]
        self.assertTrue(identity)
        self.assertEqual(identity[0].check, "denylisted-term")

    def test_history_identity_email_is_flagged_unless_the_owner_approved_it(self) -> None:
        # Drop inherited GIT_DIR, GIT_WORK_TREE and similar so every Git call targets the temporary repository.
        clean = clean_git_environment()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, clean, clear=True):
            root = Path(tmp)
            subprocess.run(["git", "init", str(root)], check=True, capture_output=True)
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Alice Example",
                "GIT_AUTHOR_EMAIL": "alice@acme-internal.io",
                "GIT_COMMITTER_NAME": "GitHub",
                "GIT_COMMITTER_EMAIL": "noreply@github.com",
            }
            subprocess.run(
                ["git", "-C", str(root), "commit", "--allow-empty", "-m", "ask alice@acme-internal.io"],
                check=True,
                env=env,
                capture_output=True,
            )
            findings, _ = check_pii.scan_history(root, [])
        self.assertEqual(
            [(f.path.rsplit("/", 1)[-1], f.check) for f in findings],
            [("commit-identity", "email-address"), ("commit-message", "email-address")],
        )

    def test_history_identity_email_passes_only_when_the_owner_listed_it(self) -> None:
        clean = clean_git_environment()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, clean, clear=True):
            root = Path(tmp)
            subprocess.run(["git", "init", str(root)], check=True, capture_output=True)
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Owner",
                "GIT_AUTHOR_EMAIL": "owner@acme-internal.io",
                "GIT_COMMITTER_NAME": "GitHub",
                "GIT_COMMITTER_EMAIL": "noreply@github.com",
            }
            subprocess.run(
                ["git", "-C", str(root), "commit", "--allow-empty", "-m", "clean message"],
                check=True,
                env=env,
                capture_output=True,
            )
            approved, _ = check_pii.scan_history(
                root, [], check_pii.allowed_emails_from("Owner@Acme-Internal.io, x@y.io")
            )
            unapproved, _ = check_pii.scan_history(root, [])
        self.assertEqual(approved, [])
        self.assertEqual(
            [(f.path.rsplit("/", 1)[-1], f.check) for f in unapproved], [("commit-identity", "email-address")]
        )

    def test_allowed_email_list_is_parsed_case_insensitively_and_ignores_blanks(self) -> None:
        self.assertEqual(check_pii.allowed_emails_from(""), frozenset())
        self.assertEqual(
            check_pii.allowed_emails_from(" A@Example.org ,, b@corp.io "), frozenset({"a@example.org", "b@corp.io"})
        )

    def test_assistant_trailer_no_reply_address_is_allowed(self) -> None:
        self.assertEqual(self.kinds("Co-Authored-By: Claude <noreply@anthropic.com>"), [])
        self.assertEqual(self.kinds("Co-Authored-By: Claude <noreply@anthropic.org>"), ["email-address"])

    def test_github_service_addresses_are_allowed_but_other_addresses_are_not(self) -> None:
        text = (
            "GitHub\tnoreply@github.com\n"
            "Signed-off-by: dependabot[bot] <support@github.com>\n"
            "contact dev@acme-internal.io\n"
        )
        findings = check_pii.scan_text("history/abc/commit-message", text, [])
        self.assertEqual([(f.line, f.check) for f in findings], [(3, "email-address")])


if __name__ == "__main__":
    unittest.main()

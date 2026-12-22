"""Runner flags after the repository path are read by the runner; everything else goes to CodeRabbit."""

from __future__ import annotations

import unittest

from fluffle.cli import parse_argv
from fluffle.review import redact_command


def parse(*argv: str):
    return parse_argv(["review", *argv])


class ReviewFlagTests(unittest.TestCase):
    def test_dry_run_after_repo_is_the_runner_flag(self) -> None:
        args = parse("/repo", "--dry-run", "--base", "main")
        self.assertTrue(args.dry_run)
        self.assertEqual(args.review_args, ["--base", "main"])

    def test_wait_and_preflight_after_repo_are_runner_flags(self) -> None:
        args = parse("/repo", "--uncommitted", "--wait", "--preflight")
        self.assertTrue(args.wait)
        self.assertTrue(args.preflight)
        self.assertEqual(args.review_args, ["--uncommitted"])

    def test_profile_and_max_files_are_taken_in_both_forms(self) -> None:
        args = parse("/repo", "--profile", "team-b", "--max-files=200", "--uncommitted")
        self.assertEqual(args.profile, "team-b")
        self.assertEqual(args.max_files, 200)
        self.assertEqual(args.review_args, ["--uncommitted"])

    def test_double_dash_hands_everything_after_it_to_coderabbit_unchanged(self) -> None:
        args = parse("/repo", "--", "--dry-run", "--wait")
        self.assertFalse(args.dry_run)
        self.assertFalse(args.wait)
        self.assertEqual(args.review_args, ["--dry-run", "--wait"])

    def test_api_key_is_left_in_the_review_arguments_for_the_review_command_to_refuse(self) -> None:
        args = parse("/repo", "--api-key", "value-1", "--uncommitted")
        self.assertEqual(args.review_args, ["--api-key", "value-1", "--uncommitted"])

    def test_api_key_is_redacted_in_command_output(self) -> None:
        cmd = ["docker", "run", "img", "review", "--api-key", "value-1", "--api-key=value-2", "--base", "main"]
        shown = redact_command(cmd)
        self.assertNotIn("value-1", shown)
        self.assertNotIn("value-2", shown)
        self.assertEqual(shown[-2:], ["--base", "main"])

    def test_missing_or_bad_values_are_usage_errors(self) -> None:
        from fluffle.config import ConfigError

        with self.assertRaises(ConfigError):
            parse("/repo", "--profile")
        with self.assertRaises(ConfigError):
            parse("/repo", "--max-files", "many")


if __name__ == "__main__":
    unittest.main()

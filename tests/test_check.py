"""The test subprocess must use fixture repositories even when Git invokes the gate."""

import unittest
from unittest import mock

from scripts import check


class CheckEnvironmentTests(unittest.TestCase):
    def test_only_test_commands_drop_git_hook_environment(self) -> None:
        for mode in ("staged", "full"):
            with (
                self.subTest(mode=mode),
                mock.patch.dict(check.os.environ, {"GIT_DIR": "hook-git-dir", "GIT_INDEX_FILE": "hook-index"}),
                mock.patch.object(check.shutil, "which", return_value="installed"),
                mock.patch.object(check.subprocess, "run", return_value=mock.Mock(returncode=0)) as run,
            ):
                test_step = check.steps(mode)[0]
                self.assertEqual(check.run(test_step, skip_missing=False), "pass")
                test_env = run.call_args.kwargs["env"]
                self.assertNotIn("GIT_DIR", test_env)
                self.assertNotIn("GIT_INDEX_FILE", test_env)

                lint_step = next(step for step in check.steps(mode) if step.name == "ruff lint")
                self.assertEqual(check.run(lint_step, skip_missing=False), "pass")
                lint_env = run.call_args.kwargs["env"]
                self.assertEqual(lint_env["GIT_INDEX_FILE"], "hook-index")

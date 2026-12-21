"""The test subprocess must use fixture repositories even when Git invokes the gate."""

import subprocess
import tempfile
import unittest
from pathlib import Path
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


class MarkdownLinkGateTests(unittest.TestCase):
    def _gate(self, root: Path, mode: str) -> tuple[int, str]:
        step = next(step for step in check.steps(mode) if step.name == "Markdown links and heading anchors")
        result = subprocess.run(
            [*step.cmd, "--root", str(root)], cwd=check.ROOT, capture_output=True, text=True, check=False
        )
        return result.returncode, result.stdout + result.stderr

    def test_configured_gate_fails_for_broken_path_and_anchor(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "README.md").write_text(
                "[missing](absent.md) and [bad anchor](target.md#no-such-heading)\n\n"
                '![diagram](missing.png) or <a href="missing.html">HTML</a>\n',
                encoding="utf-8",
            )
            (root / "target.md").write_text("# Available heading\n", encoding="utf-8")

            for mode in ("staged", "full"):
                with self.subTest(mode=mode):
                    status, output = self._gate(root, mode)
                    self.assertEqual(status, 1)
                    self.assertIn("broken relative link: absent.md", output)
                    self.assertIn("broken heading anchor #no-such-heading", output)
                    self.assertIn("broken relative link: missing.png", output)
                    self.assertIn("broken relative link: missing.html", output)

    def test_configured_gate_checks_absolute_links_to_this_repository(self) -> None:
        repo = "https://github.com/automationtester-in/fluffle/"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "docs").mkdir()
            (root / "docs" / "guide.md").write_text("# Present\n", encoding="utf-8")
            (root / "README.md").write_text(
                f"[ok]({repo}blob/main/docs/guide.md#present) [folder]({repo}tree/main/docs)\n"
                f"[other branch]({repo}blob/dev/absent.md) [elsewhere](https://example.com/absent.md)\n",
                encoding="utf-8",
            )
            status, output = self._gate(root, "full")
            self.assertEqual(status, 0, output)

            (root / "README.md").write_text(
                f"[gone]({repo}blob/main/docs/absent.md) [bad]({repo}blob/main/docs/guide.md#absent)\n",
                encoding="utf-8",
            )
            status, output = self._gate(root, "full")
            self.assertEqual(status, 1)
            self.assertIn(f"broken relative link: {repo}blob/main/docs/absent.md", output)
            self.assertIn(f"broken heading anchor #absent in {Path('docs', 'guide.md')}", output)

    def test_configured_gate_accepts_relative_root_duplicate_unicode_and_code_links(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "README.md").write_text(
                "[root](/docs/guide.md#café_test)\n"
                "[relative](docs/guide.md#same-heading-1)\n"
                "[explicit](docs/guide.md#stable)\n"
                "[image heading](docs/guide.md#-title)\n"
                "\n~~~md\n[ignored](not-a-link.md)\n<a href='ignored.html'>Example</a>\n~~~\n",
                encoding="utf-8",
            )
            docs = root / "docs"
            docs.mkdir()
            (docs / "logo.png").touch()
            (docs / "guide.md").write_text(
                '# Same heading\n# Same heading\n# Café_Test\n# ![Logo](logo.png) Title\n\n<a name="stable"></a>\n',
                encoding="utf-8",
            )

            status, output = self._gate(root, "staged")

        self.assertEqual(status, 0, output)

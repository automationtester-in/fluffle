"""A checkout under review can be the current directory. Nothing in it may run on the host."""

from __future__ import annotations

import ast
import contextlib
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fluffle import cli

SOURCE = Path(cli.__file__).parent


class CheckoutImportTrustTests(unittest.TestCase):
    def test_every_python_child_leaves_the_current_directory_off_its_import_path(self) -> None:
        launches = []
        for path in sorted(SOURCE.glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.List) and node.elts and ast.unparse(node.elts[0]) == "sys.executable":
                    launches.append(path.name)
                    with self.subTest(file=path.name, line=node.lineno):
                        self.assertEqual(ast.unparse(node.elts[1]), "'-P'")
        self.assertEqual(launches, ["cli.py", "cli.py", "docker.py"])

    @unittest.skipUnless(os.name == "nt", "only Windows looks for programs in the current directory")
    def test_windows_does_not_run_a_program_from_the_current_directory(self) -> None:
        name = "fluffle-planted-program.exe"
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ):
            os.environ.pop("NoDefaultCurrentDirectoryInExePath", None)
            shutil.copy(Path(os.environ["SYSTEMROOT"]) / "System32" / "whoami.exe", Path(tmp) / name)
            with contextlib.chdir(tmp):
                subprocess.run([name], capture_output=True, check=True)  # proves the risk this test covers
                with contextlib.redirect_stdout(io.StringIO()):
                    cli.main(["completion", "bash"])
                with self.assertRaises(FileNotFoundError):
                    subprocess.run([name], capture_output=True, check=False)

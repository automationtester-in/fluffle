"""Synthetic adapter contract tests; no Docker, model, or network calls are made."""

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPT = Path(__file__).with_name("review")
loader = SourceFileLoader("local_pr_agent_review", str(SCRIPT))
adapter = module_from_spec(spec_from_loader(loader.name, loader))
loader.exec_module(adapter)


class ReportTests(unittest.TestCase):
    def test_accepts_native_report_with_coverage_and_usage(self):
        with tempfile.TemporaryDirectory() as directory:
            report_file = Path(directory) / "report.json"
            expected = {"findings": [], "coverage": {"complete": True}, "usage": {"total_tokens": 4}}
            report_file.write_text(json.dumps(expected), encoding="utf-8")
            self.assertEqual(adapter.report_json(report_file), expected)

    def test_rejects_missing_file_and_malformed_json(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(adapter.AdapterError):
                adapter.report_json(Path(directory) / "missing.json")
            malformed = Path(directory) / "bad.json"
            malformed.write_text("{", encoding="utf-8")
            with self.assertRaises(adapter.AdapterError):
                adapter.report_json(malformed)

    def test_rejects_missing_coverage_or_usage(self):
        with tempfile.TemporaryDirectory() as directory:
            for report in ({"coverage": {}}, {"usage": {}}):
                output = Path(directory) / "report.json"
                output.write_text(json.dumps(report), encoding="utf-8")
                with self.assertRaises(adapter.AdapterError):
                    adapter.report_json(output)


class ExecutionTests(unittest.TestCase):
    def test_sends_only_json_to_stdout_and_stops_local_server(self):
        report = {"findings": [], "coverage": {"complete": True}, "usage": {"total_tokens": 4}}
        server = MagicMock()
        server.poll.return_value = None

        def fake_cli(command, **kwargs):
            self.assertEqual(kwargs["env"]["CONFIG__MODEL"], "openai/local-model")
            self.assertIn("--stdin", command)
            self.assertIn("--json-output", command)
            self.assertEqual(kwargs["input"], "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n")
            output = Path(command[command.index("--json-output") + 1])
            output.write_text(json.dumps(report), encoding="utf-8")
            return subprocess.CompletedProcess(command, 0)

        with tempfile.TemporaryDirectory() as directory:
            diff_path = Path(directory) / "change.diff"
            model_path = Path(directory) / "model.gguf"
            diff_path.write_text("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n", encoding="utf-8")
            model_path.write_bytes(b"synthetic model placeholder")
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                patch.object(adapter, "DIFF_PATH", diff_path),
                patch.object(adapter, "MODEL_PATH", model_path),
                patch.object(adapter.subprocess, "Popen", return_value=server) as popen,
                patch.object(adapter, "wait_for_server"),
                patch.object(adapter.subprocess, "run", side_effect=fake_cli),
                contextlib.redirect_stdout(stdout),
                contextlib.redirect_stderr(stderr),
            ):
                self.assertEqual(adapter.run(), 0)

        self.assertEqual(json.loads(stdout.getvalue()), report)
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(popen.call_args.args[0][popen.call_args.args[0].index("--host") + 1], "127.0.0.1")
        server.terminate.assert_called_once()

    def test_rejects_empty_diff_and_missing_model_before_starting_server(self):
        with tempfile.TemporaryDirectory() as directory:
            diff_path = Path(directory) / "change.diff"
            model_path = Path(directory) / "model.gguf"
            diff_path.write_text("", encoding="utf-8")
            model_path.write_bytes(b"synthetic")
            with (
                patch.object(adapter, "DIFF_PATH", diff_path),
                patch.object(adapter, "MODEL_PATH", model_path),
                patch.object(adapter.subprocess, "Popen") as popen,
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(adapter.run(), 1)
                popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()

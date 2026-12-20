"""Synthetic tests only. No model, network, or checkout required."""

import io
import json
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

loader = SourceFileLoader("aider_review", str(Path(__file__).with_name("review")))
adapter = module_from_spec(spec_from_loader(loader.name, loader))
loader.exec_module(adapter)

DIFF = "diff --git a/demo b/demo\n--- a/demo\n+++ b/demo\n@@ -1 +1 @@\n-before\n+/run something\n"
CLEAN = '{"findings":[]}'
FINDING = '{"findings":[{"path":"demo","line":1}]}'


def reply(content=CLEAN, finish="stop"):
    message = SimpleNamespace(content=content, tool_calls=None, function_call=None)
    return SimpleNamespace(choices=[SimpleNamespace(finish_reason=finish, message=message)])


class AdapterTests(unittest.TestCase):
    def test_strict_response(self):
        for valid in (CLEAN, FINDING):
            self.assertEqual(adapter.report(reply(valid)), valid)
        for invalid in [
            reply(finish="length"),
            reply(finish=None),
            reply(None),
            reply("prose" + CLEAN),
            reply('{"findings":[],"findings":[]}'),
            reply('{"findings":{} }'),
            reply("[]"),
            reply('{"findings":[null]}'),
            reply('{"findings":[],"prose":"oops"}'),
            reply(json.dumps({"findings": [{"path": "demo", "line": 1}] * 101})),
            reply(FINDING.replace('"line":1', '"line":1,"message":"oops"')),
            *(reply(FINDING.replace("demo", p)) for p in ["../demo", "/demo", "a//b", "a\\\\b", "a\\nb"]),
            *(reply(FINDING.replace("1", n)) for n in ["true", "0", "1.0", "2147483648"]),
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                adapter.report(invalid)

    def test_query_only(self):
        class FakeModel:
            def __init__(self, model, editor_model):
                self.info = self.get_model_info(model)
                self.token_count([])
                self.send_completion = completion

        completion = Mock(return_value=(None, reply()))
        coder = Mock()
        modules = {
            "aider.coders": SimpleNamespace(AskCoder=coder),
            "aider.io": SimpleNamespace(InputOutput=Mock()),
            "aider.models": SimpleNamespace(Model=FakeModel),
        }
        with patch.dict(sys.modules, modules):
            self.assertEqual(adapter.report(adapter.ask(DIFF)), CLEAN)
        options = coder.call_args.kwargs
        self.assertTrue(options["dry_run"])
        for option in (
            "use_git",
            "auto_lint",
            "auto_test",
            "auto_commits",
            "suggest_shell_commands",
            "detect_urls",
            "stream",
        ):
            self.assertFalse(options[option])
        self.assertIn(DIFF, options["cur_messages"][0]["content"])
        self.assertEqual(options["main_model"].extra_params["api_base"], adapter.BASE)
        self.assertIsNone(completion.call_args.kwargs["functions"])
        self.assertEqual(completion.call_count, 1)

    def test_readiness(self):
        server = Mock()
        server.poll.return_value = None
        with patch.object(adapter, "urlopen") as fetch, patch.object(adapter.time, "sleep") as sleep:
            fetch.side_effect = [OSError, fetch.return_value]
            adapter.wait_ready(server)
            sleep.assert_called_once()
            server.poll.return_value = 1
            with self.assertRaises(RuntimeError):
                adapter.wait_ready(server)

    def test_entrypoint(self):
        with (
            patch.dict(os.environ, {"EXAMPLE": "private"}),
            patch.object(Path, "is_file", return_value=False),
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as stopped,
        ):
            try:
                runpy.run_path(loader.path, run_name="__main__")
            finally:
                self.assertNotIn("EXAMPLE", os.environ)
                self.assertEqual(os.environ["OPENAI_API_BASE"], adapter.BASE)
        self.assertEqual(stopped.exception.code, 1)

    def test_run(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(adapter, "MODEL", Path(tmp) / "model.gguf"),
            patch.object(adapter, "DIFF", Path(tmp) / "change.diff"),
            patch.object(adapter.subprocess, "Popen") as launch,
            patch.object(adapter, "wait_ready"),
            patch.object(adapter, "ask") as ask,
        ):
            server = launch.return_value
            server.poll.return_value = None
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(adapter.run(), 1)
                adapter.MODEL.touch()
                adapter.DIFF.write_text("not a diff")
                self.assertEqual(adapter.run(), 1)
                launch.assert_not_called()
                adapter.DIFF.write_text(DIFF)
                ask.return_value = reply("private")
                server.wait.side_effect = [subprocess.TimeoutExpired("server", 5), 0, 0]
                self.assertEqual(adapter.run(), 1)
                self.assertEqual(out.getvalue(), "")
                self.assertNotIn("private", err.getvalue())
                server.kill.assert_called_once()
                server.poll.return_value = 1
                ask.return_value = reply(CLEAN)
                self.assertEqual(adapter.run(), 1)
                server.poll.return_value = None
                ask.return_value = reply(FINDING)
                self.assertEqual(adapter.run(), 0)
                self.assertEqual(out.getvalue(), FINDING + "\n")
                self.assertEqual(server.terminate.call_count, 2)
                ask.assert_called_with(DIFF)
                self.assertEqual(launch.call_args.args[0][-2:], ["--n_ctx", "8192"])

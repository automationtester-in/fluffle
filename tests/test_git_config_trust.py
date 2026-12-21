"""Repository-local Git config must not run programs during Fluffle's own Git calls."""

from __future__ import annotations

import ast
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from fluffle import docker, gitenv, request_store, review
from fluffle.config import ConfigError
from fluffle.request_store import RequestStore
from fluffle.state import State
from tests.support import Workspace
from tests.test_cli_commands import run

SOURCE = Path(__file__).resolve().parents[1] / "src" / "fluffle"


def _plain_git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    """Git without Fluffle's hardening, used only to build fixtures and prove they are hostile."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "gc.auto=0", "-c", "maintenance.auto=false", *args],
        check=False,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
        env=env,
    )


class GitConfigOverrideTests(unittest.TestCase):
    def test_settings_follow_inherited_command_line_config(self) -> None:
        env = gitenv.with_git_config(
            {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*"},
            [("core.fsmonitor", "false")],
        )
        self.assertEqual(env["GIT_CONFIG_COUNT"], "2")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "safe.directory")
        self.assertEqual((env["GIT_CONFIG_KEY_1"], env["GIT_CONFIG_VALUE_1"]), ("core.fsmonitor", "false"))

    def test_an_unusable_inherited_count_starts_over(self) -> None:
        for count in ("bogus", "-3", ""):
            env = gitenv.with_git_config({"GIT_CONFIG_COUNT": count}, [("core.pager", "cat")])
            self.assertEqual(env["GIT_CONFIG_COUNT"], "1")
            self.assertEqual(env["GIT_CONFIG_KEY_0"], "core.pager")

    def test_checkout_environment_pins_every_program_setting(self) -> None:
        with mock.patch.dict(os.environ, {"GIT_DIR": "/elsewhere", "GIT_CONFIG_COUNT": "0"}):
            env = gitenv.git_checkout_environment()
        self.assertNotIn("GIT_DIR", env)
        count = int(env["GIT_CONFIG_COUNT"])
        settings = {env[f"GIT_CONFIG_KEY_{index}"]: env[f"GIT_CONFIG_VALUE_{index}"] for index in range(count)}
        self.assertEqual(settings["core.fsmonitor"], "false")
        self.assertEqual(settings["core.hooksPath"], os.devnull)
        self.assertEqual(settings["protocol.allow"], "never")
        self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(env["GIT_NO_LAZY_FETCH"], "1")

    def test_git_version_is_parsed_or_unknown(self) -> None:
        cases = (
            (subprocess.CompletedProcess(["git"], 0, "git version 2.53.0\n", ""), (2, 53)),
            (subprocess.CompletedProcess(["git"], 0, "git version unknown\n", ""), None),
            (OSError("no git"), None),
        )
        for result, expected in cases:
            with self.subTest(expected=expected):
                patched = {"side_effect": result} if isinstance(result, Exception) else {"return_value": result}
                with mock.patch.object(gitenv.subprocess, "run", **patched):
                    self.assertEqual(gitenv.git_version(), expected)

    def test_capture_fails_closed_when_the_scope_query_fails(self) -> None:
        """An old Git rejects --show-scope; a slow one times out. Neither may leave filters enabled."""
        failures = (
            {"return_value": subprocess.CompletedProcess(["git"], 129, b"", b"error: unknown option `show-scope'")},
            {"side_effect": subprocess.TimeoutExpired(["git"], 60)},
        )
        for patched in failures:
            with self.subTest(patched=patched):
                with mock.patch.object(gitenv.subprocess, "run", **patched):
                    with self.assertRaisesRegex(ConfigError, "needs Git 2.31 or later"):
                        request_store._working_file_environment(Path("."))

    def test_review_file_count_skips_status_when_the_scope_query_fails(self) -> None:
        calls = []

        def fail_scope_query(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess:
            calls.append(args)
            return subprocess.CompletedProcess(args, 129, b"", b"error: unknown option")

        with mock.patch.object(gitenv.subprocess, "run", side_effect=fail_scope_query):
            self.assertIsNone(review.changed_file_count(Path("."), ["--uncommitted"]))
        self.assertEqual(len(calls), 1)
        self.assertIn("--show-scope", calls[0])

    def test_filter_lookup_failure_is_reported(self) -> None:
        failed = subprocess.CompletedProcess(["git"], 128, b"", b"fatal")
        with mock.patch.object(gitenv.subprocess, "run", return_value=failed):
            with self.assertRaises(subprocess.CalledProcessError):
                gitenv.git_checkout_environment(Path("."))

    def test_only_checkout_scopes_are_disabled_once_per_driver(self) -> None:
        listing = b"global\0filter.lfs.clean\0local\0filter.a.b.clean\0worktree\0filter.a.b.smudge\0local\0filter.\0"
        found = subprocess.CompletedProcess(["git"], 0, listing, b"")
        with mock.patch.object(gitenv.subprocess, "run", return_value=found):
            self.assertEqual(gitenv.untrusted_filter_drivers(Path("."), {}), ["a.b"])

    def test_capture_reports_unreadable_config(self) -> None:
        with mock.patch.object(request_store, "git_checkout_environment", side_effect=OSError("no git")):
            with self.assertRaisesRegex(ConfigError, "could not read the repository's Git configuration"):
                request_store._working_file_environment(Path("."))


class HostGitCallsUseTheHardenedEnvironmentTests(unittest.TestCase):
    def test_every_host_git_subprocess_passes_an_environment(self) -> None:
        """A `git` subprocess without `env=` would inherit no overrides and read the checkout's programs."""
        unhardened = []
        for path in sorted(SOURCE.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not node.args or not isinstance(node.args[0], ast.List):
                    continue
                first = node.args[0].elts[:1]
                if not (first and isinstance(first[0], ast.Constant) and first[0].value == "git"):
                    continue
                if not any(keyword.arg == "env" for keyword in node.keywords):
                    unhardened.append(f"{path.name}:{node.lineno}")
        self.assertEqual(unhardened, [])

    def test_modules_that_run_git_build_their_environment_from_gitenv(self) -> None:
        for name in ("onboard.py", "policy.py", "request_store.py", "review.py"):
            self.assertIn("from fluffle.gitenv import", (SOURCE / name).read_text(encoding="utf-8"), name)


@unittest.skipIf(os.name == "nt", "the hostile fixture uses POSIX shell scripts")
@unittest.skipUnless(shutil.which("git"), "needs git")
class HostileCheckoutTests(unittest.TestCase):
    """A checkout whose own config names marker-writing programs for every Git hook point Fluffle could reach."""

    def setUp(self) -> None:
        self.ws = Workspace(self)
        global_config = self.ws.base / "global-gitconfig"
        global_config.write_text("", encoding="utf-8")
        environment = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_config), "GIT_CONFIG_NOSYSTEM": "1"})
        environment.start()
        self.addCleanup(environment.stop)
        self.repo = self.ws.root / "projects" / "app"
        shutil.rmtree(self.repo / ".git")
        self.marker = self.ws.base / "ran.txt"
        tools = self.ws.base / "tools"
        tools.mkdir()
        scripts = {
            # Reading stdin would wait forever for fsmonitor, so it only reports and fails.
            "fsmonitor": "exit 1",
            "filter": "cat",
            "textconv": 'cat "$1"',
            "external": "exit 0",
            "hook": "exit 0",
        }
        for name, body in scripts.items():
            script = tools / name
            script.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.marker}"\n{body}\n', encoding="utf-8")
            script.chmod(0o700)
        hooks = tools / "hooks"
        hooks.mkdir()
        for hook in ("post-index-change", "pre-auto-gc", "reference-transaction", "post-checkout"):
            (hooks / hook).symlink_to(tools / "hook")
        self.assertEqual(_plain_git(self.repo, "init", "-q", "-b", "main").returncode, 0)
        (self.repo / ".gitattributes").write_text("*.txt filter=hostile diff=hostile\n", encoding="utf-8")
        (self.repo / "tracked.txt").write_text("base\n", encoding="utf-8")
        _plain_git(self.repo, "add", ".")
        _plain_git(
            self.repo, "-c", "user.name=alice-example", "-c", "user.email=alice@example.com", "commit", "-qm", "base"
        )
        for key, value in (
            ("core.fsmonitor", str(tools / "fsmonitor")),
            ("core.hooksPath", str(hooks)),
            ("core.pager", str(tools / "external")),
            ("filter.hostile.clean", str(tools / "filter")),
            ("filter.hostile.smudge", str(tools / "filter")),
            ("filter.hostile.required", "true"),
            ("diff.hostile.textconv", str(tools / "textconv")),
            ("diff.hostile.command", str(tools / "external")),
            ("diff.external", str(tools / "external")),
        ):
            _plain_git(self.repo, "config", key, value)
        (self.repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
        (self.repo / "new.txt").write_text("untracked\n", encoding="utf-8")
        # Prove the fixture is hostile: plain Git runs the checkout's programs.
        _plain_git(self.repo, "status", "--porcelain")
        _plain_git(self.repo, "diff")
        self.assertTrue(self.marker.read_text(encoding="utf-8"))
        self.marker.unlink()

    def assert_nothing_ran(self) -> None:
        ran = self.marker.read_text(encoding="utf-8") if self.marker.exists() else ""
        self.assertEqual(ran, "")

    def test_saving_and_restoring_a_request_runs_nothing(self) -> None:
        store = RequestStore(State(self.ws.base / "request-state"))
        row = store.create(self.repo, "projects/app", local=True, include_untracked=True, profiles=("team-a",))
        with store.materialize(row["id"]) as checkout:
            self.assertEqual((checkout / "tracked.txt").read_text(encoding="utf-8"), "changed\n")
            self.assertEqual((checkout / "new.txt").read_text(encoding="utf-8"), "untracked\n")
        self.assert_nothing_ran()

    def test_saving_a_committed_range_runs_nothing(self) -> None:
        store = RequestStore(State(self.ws.base / "request-state"))
        store.create(self.repo, "projects/app", base="HEAD", profiles=("team-a",))
        self.assert_nothing_ran()

    def test_review_preflight_runs_nothing(self) -> None:
        for scope in (["--uncommitted"], ["--base", "main"]):
            with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container") as container:
                rc, cap = run(self.ws.argv("review", str(self.repo), "--dry-run", *scope))
            self.assertEqual(rc, 0, cap.text + cap.errtext)
            container.assert_not_called()
            self.assert_nothing_ran()

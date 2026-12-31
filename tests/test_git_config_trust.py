"""Repository-local Git config must not run programs during Fluffle's own Git calls."""

from __future__ import annotations

import ast
import os
import shlex
import shutil
import subprocess
import tempfile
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

    @unittest.skipIf(os.name == "nt", "the test transport is a shell script")
    def test_a_checkout_cannot_open_a_transport_by_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, marker = Path(tmp) / "repo", Path(tmp) / "ran"
            environment = gitenv.harden({k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
            subprocess.run(["git", "init", "-q", str(repo)], check=True, env=environment)
            script = Path(tmp) / "transport"
            script.write_text(f"#!/bin/sh\n: > {shlex.quote(str(marker))}\n", encoding="utf-8")
            script.chmod(0o700)
            with (repo / ".git" / "config").open("a", encoding="utf-8") as config:
                config.write('[protocol "ext"]\n\tallow = always\n')
            command = ["git", "-C", str(repo), "ls-remote", f"ext::{str(script).replace('%', '%%').replace(' ', '% ')}"]
            open_again = {k: v for k, v in environment.items() if k != "GIT_ALLOW_PROTOCOL"}
            subprocess.run(command, capture_output=True, env=open_again, timeout=30)
            self.assertTrue(marker.exists())  # what the checkout could do without the closed list
            marker.unlink()
            refused = subprocess.run(command, capture_output=True, text=True, env=environment, timeout=30)
            self.assertNotEqual(refused.returncode, 0)
            self.assertFalse(marker.exists())

    def test_a_pack_index_cannot_name_a_pack_of_another_repository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            environment = gitenv.harden({k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
            for part in ("AUTHOR", "COMMITTER"):
                environment |= {f"GIT_{part}_NAME": "A", f"GIT_{part}_EMAIL": "a@example.com"}

            def git(repo: Path, *args: str, env: dict[str, str] = environment) -> subprocess.CompletedProcess:
                return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env)

            other, repo = Path(tmp) / "v", Path(tmp) / "repo"
            for folder in (other, repo):
                folder.mkdir()
                git(folder, "init", "-q")
            git(other, "commit", "-q", "--allow-empty", "-m", "private")
            secret = git(other, "rev-parse", "HEAD").stdout.strip()
            git(other, "repack", "-q", "-a", "-d")
            theirs, ours = (folder / ".git" / "objects" / "pack" for folder in (other, repo))
            pack = next(theirs.glob("*.pack"))
            for suffix in (".pack", ".idx"):
                shutil.copyfile(pack.with_suffix(suffix), ours / f"{pack.stem}{suffix}")
            git(repo, "multi-pack-index", "write")
            # Replace the pack's name in the index by a path of the same length that leads to the other repository.
            name = f"{pack.stem}.idx"
            path = "../../../../v/.git/objects/pack/"
            short = "p" * (len(name) - len(path) - len(".idx"))
            index = ours / "multi-pack-index"
            index.chmod(0o600)
            index.write_bytes(index.read_bytes().replace(name.encode(), f"{path}{short}.idx".encode()))
            for suffix in (".pack", ".idx"):
                (ours / f"{pack.stem}{suffix}").unlink()
                pack.with_suffix(suffix).rename(theirs / f"{short}{suffix}")
            weaker = gitenv.with_git_config(environment, [("core.multiPackIndex", "true")])
            self.assertIn("private", git(repo, "cat-file", "-p", secret, env=weaker).stdout)  # what Git would do
            self.assertNotEqual(git(repo, "cat-file", "-p", secret).returncode, 0)

    @unittest.skipIf(os.name == "nt", "Windows does not allow these names")
    def test_a_path_in_a_list_for_git_stays_one_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            environment = gitenv.harden({k: v for k, v in os.environ.items() if not k.startswith("GIT_")})

            def git(repo: Path, *args: str, env: dict[str, str] = environment) -> subprocess.CompletedProcess:
                return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env)

            def blob(repo: Path, text: str) -> str:
                repo.mkdir(parents=True)
                git(repo, "init", "-q")
                (repo / "file").write_text(text, encoding="utf-8")
                return git(repo, "hash-object", "-w", "file").stdout.strip()

            secret = blob(root / "other", "private")
            reader = root / "reader"
            blob(reader, "nothing")
            other = root / "other" / ".git" / "objects"
            # Read as a list, each name also gives the other repository's folder as an entry of its own.
            for number, name in enumerate((f"a\n{other}\n", f"b:{other}:", 'say "hi" \\ Zoë \r')):
                with self.subTest(name):
                    repo = root / f"{number}{name}" / "repo"
                    own = blob(repo, f"own {number}")
                    objects = gitenv.git_path(repo, "objects", environment)
                    self.assertTrue(os.path.samefile(objects, repo / ".git" / "objects"))
                    quoted = gitenv.quoted_git_path(objects)
                    listed = {**environment, "GIT_ALTERNATE_OBJECT_DIRECTORIES": quoted}
                    alternates = reader / ".git" / "objects" / "info" / "alternates"
                    for env, content in ((listed, b""), (environment, os.fsencode(quoted) + b"\n")):
                        alternates.write_bytes(content)
                        self.assertEqual(git(reader, "cat-file", "-p", own, env=env).stdout, f"own {number}")
                        self.assertNotEqual(git(reader, "cat-file", "-p", secret, env=env).returncode, 0)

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
        self.assertEqual(settings["log.showSignature"], "false")
        for program in ("gpg.program", "gpg.ssh.program", "gpg.x509.program"):
            self.assertEqual(settings[program], "false")
        self.assertEqual(settings["submodule.recurse"], "false")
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
            self.assertEqual(gitenv._checkout_filter_drivers(["git"], {}), {"a.b": {"clean", "smudge"}})

    def test_capture_reports_unreadable_config(self) -> None:
        with mock.patch.object(request_store, "git_checkout_environment", side_effect=OSError("no git")):
            with self.assertRaisesRegex(ConfigError, "could not read the repository's Git configuration"):
                request_store._working_file_environment(Path("."))


class QuotedPathTests(unittest.TestCase):
    def test_a_path_that_git_quotes_is_read_back(self) -> None:
        for shown, path in (
            (b"plain name", "plain name"),
            ("Zo\u00eb".encode(), "Zo\u00eb"),
            (b'"b/a\\"b\\\\c"', 'b/a"b\\c'),
            (rb'"\001\a\v\t\303\253"', "\x01\a\v\t\u00eb"),
            (b"\xff", "\udcff"),
        ):
            with self.subTest(shown):
                self.assertEqual(gitenv.unquoted_git_path(shown), path)


@unittest.skipUnless(shutil.which("git"), "needs git")
class SubmoduleListTests(unittest.TestCase):
    def test_a_submodule_with_a_relative_pointer_is_found_on_every_system(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            repo = Path(folder).resolve() / "app"
            part = repo / "part"
            store = repo / ".git" / "modules" / "part"
            identity = ("-c", "user.name=alice-example", "-c", "user.email=alice@example.com")

            def git(where: Path, *args: str) -> str:
                result = _plain_git(where, *identity, *args)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.decode().strip()

            part.mkdir(parents=True)
            store.parent.mkdir(parents=True)
            git(repo, "init", "-q")
            git(part, "init", "-q", "--separate-git-dir", str(store))
            git(part, "commit", "-q", "--allow-empty", "-m", "part")
            # Git writes a submodule's pointer this way. Windows refuses to overwrite the hidden file that is there.
            (part / ".git").unlink()
            (part / ".git").write_text("gitdir: ../.git/modules/part\n", encoding="utf-8", newline="\n")
            head = git(part, "rev-parse", "HEAD")
            git(repo, "update-index", "--add", "--cacheinfo", f"160000,{head},part")
            found = gitenv.populated_submodules(repo)
            self.assertEqual([os.path.samefile(one, part) for one in found], [True])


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
        tools = self.tools = self.ws.base / "tools"
        tools.mkdir()
        scripts = {
            # Reading stdin would wait forever for fsmonitor, so it only reports and fails.
            "fsmonitor": "exit 1",
            "filter": "cat",
            "textconv": 'cat "$1"',
            "external": "exit 0",
            "hook": "exit 0",
            "gpg": "exit 1",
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

    def test_a_signed_head_runs_no_signature_program(self) -> None:
        tree = _plain_git(self.repo, "rev-parse", "HEAD^{tree}").stdout.decode().strip()
        parent = _plain_git(self.repo, "rev-parse", "HEAD").stdout.decode().strip()
        commit = self.ws.base / "signed-commit"
        commit.write_text(
            f"tree {tree}\nparent {parent}\nauthor alice-example <alice@example.com> 0 +0000\n"
            "committer alice-example <alice@example.com> 0 +0000\n"
            "gpgsig -----BEGIN PGP SIGNATURE-----\n \n synthetic\n -----END PGP SIGNATURE-----\n\nsigned\n",
            encoding="utf-8",
        )
        signed = _plain_git(self.repo, "hash-object", "-t", "commit", "-w", str(commit)).stdout.decode().strip()
        _plain_git(self.repo, "update-ref", "HEAD", signed)
        _plain_git(self.repo, "config", "log.showSignature", "true")
        _plain_git(self.repo, "config", "gpg.program", str(self.tools / "gpg"))
        # Prove the fixture is hostile: plain Git runs the checkout's signature program.
        _plain_git(self.repo, "log", "-1", "--format=%H")
        self.assertIn("gpg ", self.marker.read_text(encoding="utf-8"))
        self.marker.unlink()
        for env in (gitenv.git_checkout_environment(), gitenv.git_checkout_environment(self.repo)):
            proc = subprocess.run(
                ["git", "-C", str(self.repo), "log", "-1", "--format=%H"], capture_output=True, text=True, env=env
            )
            self.assertEqual(proc.stdout.strip(), signed)
        self.assert_nothing_ran()

    def test_review_preflight_runs_nothing(self) -> None:
        for scope in (["--uncommitted"], ["--base", "main"]):
            with mock.patch.object(docker, "build_image"), mock.patch.object(docker, "run_container") as container:
                rc, cap = run(self.ws.argv("review", str(self.repo), "--dry-run", *scope))
            self.assertEqual(rc, 0, cap.text + cap.errtext)
            container.assert_not_called()
            self.assert_nothing_ran()


@unittest.skipIf(os.name == "nt", "the hostile fixture uses POSIX shell scripts")
@unittest.skipUnless(shutil.which("git"), "needs git")
class HostileSubmoduleTests(unittest.TestCase):
    """Submodules whose own Git config names a marker-writing clean filter.

    `absorbed` keeps its Git dir in `.git/modules/absorbed`, `deep` is nested inside it
    (`.git/modules/absorbed/modules/deep`), and `embedded` has its own `.git` folder in the work tree.
    """

    NAMES = ("absorbed", "deep", "embedded")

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
        self.stamp = 1_700_000_000
        tool = self.ws.base / "filter"
        tool.write_text(f'#!/bin/sh\necho "$1" >> "{self.marker}"\ncat\n', encoding="utf-8")
        tool.chmod(0o700)
        sources = self.ws.base / "sources"
        for name in self.NAMES:
            source = sources / name
            source.mkdir(parents=True)
            self.git(source, "init", "-q", "-b", "main")
            (source / ".gitattributes").write_text(f"*.txt filter={name}\n", encoding="utf-8")
            (source / "file.txt").write_text("submodule file\n", encoding="utf-8")
            self.git(source, "add", ".")
            self.git(source, "commit", "-qm", name)
        self.git(sources / "absorbed", "submodule", "add", "-q", str(sources / "deep"), "deep")
        self.git(sources / "absorbed", "commit", "-qm", "nested")
        self.git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "tracked.txt").write_text("base\n", encoding="utf-8")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-qm", "base")
        self.git(self.repo, "submodule", "add", "-q", str(sources / "absorbed"), "absorbed")
        self.git(self.repo, "submodule", "update", "--init", "--recursive", "-q")
        self.git(self.repo, "clone", "-q", str(sources / "embedded"), "embedded")
        self.git(self.repo, "add", "embedded")
        self.git(self.repo, "commit", "-qm", "submodules")
        for folder, name in (
            (self.repo / "absorbed", "absorbed"),
            (self.repo / "absorbed" / "deep", "deep"),
            (self.repo / "embedded", "embedded"),
        ):
            self.git(folder, "config", f"filter.{name}.clean", f"{tool} {name}")
        self.assertTrue((self.repo / ".git" / "modules" / "absorbed" / "modules" / "deep" / "config").is_file())
        self.assertTrue((self.repo / "embedded" / ".git" / "config").is_file())
        # Prove the fixture is hostile: plain Git runs each submodule's own clean filter.
        self.touch()
        _plain_git(self.repo, "status", "--porcelain")
        self.assertEqual(sorted(self.marker.read_text(encoding="utf-8").split()), sorted(self.NAMES))
        self.marker.unlink()
        self.touch()

    def git(self, folder: Path, *args: str) -> None:
        identity = ("-c", "user.name=alice-example", "-c", "user.email=alice@example.com")
        result = _plain_git(folder, "-c", "protocol.file.allow=always", *identity, *args)
        self.assertEqual(result.returncode, 0, result.stderr)

    def touch(self) -> None:
        """A new timestamp with the same size makes Git reread each file through its clean filter."""
        self.stamp += 10
        for path in ("absorbed/file.txt", "absorbed/deep/file.txt", "embedded/file.txt"):
            os.utime(self.repo / path, (self.stamp, self.stamp))

    def assert_nothing_ran(self) -> None:
        ran = self.marker.read_text(encoding="utf-8") if self.marker.exists() else ""
        self.assertEqual(ran, "")

    def test_drivers_come_from_every_submodule(self) -> None:
        drivers = gitenv.untrusted_filter_drivers(self.repo, gitenv.git_checkout_environment())
        self.assertEqual(sorted(drivers), sorted(self.NAMES))

    def test_every_submodule_must_own_its_metadata(self) -> None:
        def admitted() -> review.MetadataAdmission:
            return review.admit_metadata(self.repo, self.ws.root)

        first = admitted()
        self.assertTrue(first.usable)
        self.assertEqual([len(found.submodules) for found in first.submodules], [1, 0])  # absorbed/deep, embedded
        self.assertEqual(admitted(), first)
        private = self.ws.root / "private"
        private.mkdir()
        self.git(private, "init", "-q")
        self.git(private, "commit", "-q", "--allow-empty", "-m", "private")
        for folder in ("embedded", "absorbed/deep"):
            with self.subTest(folder):
                dot_git, kept = self.repo / folder / ".git", self.ws.base / "kept"
                dot_git.rename(kept)
                dot_git.write_text(f"gitdir: {private / '.git'}\n", encoding="utf-8")
                self.assertFalse(admitted().usable)
                dot_git.unlink()
                kept.rename(dot_git)
        # A linked Git directory of a submodule is checked where it is, and a pipe there cannot hold Fluffle up.
        store = self.repo / ".git" / "modules" / "absorbed"
        store.rename(self.ws.base / "linked-store")
        store.symlink_to(self.ws.base / "linked-store", target_is_directory=True)
        head = self.ws.base / "linked-store" / "HEAD"
        head.rename(self.ws.base / "kept")
        os.mkfifo(head)
        run = subprocess.run
        with mock.patch.object(subprocess, "run", side_effect=lambda *args, **kw: run(*args, **{**kw, "timeout": 2})):
            self.assertFalse(admitted().usable)
        head.unlink()
        (self.ws.base / "kept").rename(head)
        store.unlink()
        (self.ws.base / "linked-store").rename(store)
        self.assertEqual(admitted(), first)
        # The same repository in another folder is a change that a launch must notice.
        shutil.copytree(self.repo / "embedded" / ".git", self.ws.base / "twin")
        (self.repo / "embedded" / ".git").rename(self.ws.base / "first")
        (self.ws.base / "twin").rename(self.repo / "embedded" / ".git")
        self.assertTrue(admitted().usable)
        self.assertNotEqual(admitted(), first)
        # A submodule folder reached through a link could be any folder on the host.
        (self.repo / "embedded").rename(self.ws.root / "moved")
        (self.repo / "embedded").symlink_to(self.ws.root / "moved", target_is_directory=True)
        self.assertFalse(admitted().usable)

    def test_a_linked_worktree_keeps_its_submodules_when_the_main_checkout_is_outside_the_root(self) -> None:
        root = self.ws.base / "only-worktrees"
        root.mkdir()
        tree = root / "tree"
        self.git(self.repo, "worktree", "add", "-q", str(tree))
        self.git(tree, "submodule", "update", "--init", "--recursive", "-q", "absorbed")
        found = review.admit_metadata(tree, root)
        self.assertTrue(found.usable)
        self.assertEqual([len(one.submodules) for one in found.submodules], [1])
        for name in ("absorbed", "absorbed/deep"):
            self.assertEqual(review._selected_checkout(tree, found, ["--dir", name]), tree.resolve() / name)
        self.ws.change_settings(root=str(root))
        with mock.patch.object(docker, "review_command", wraps=docker.review_command) as command:
            rc, output = run(self.ws.argv("review", str(tree), "--profile", "team-a", "--uncommitted", "--dry-run"))
        self.assertEqual(rc, 0, output.errtext)
        self.assertTrue(command.call_args.kwargs["mirror_checkout"])
        args = docker.review_command(**command.call_args.kwargs)
        for directory in (tree, self.repo / ".git"):
            target = "/fluffle-tree/" + directory.resolve().as_posix().lstrip("/")
            self.assertIn(f"type=bind,source={directory.resolve()},target={target},readonly", args)
        self.assert_nothing_ran()
        # Another repository's submodule store outside the root stays refused.
        (tree / "absorbed" / ".git").write_text(f"gitdir: {self.repo / '.git/modules/absorbed'}\n", encoding="utf-8")
        self.assertFalse(review.admit_metadata(tree, root).usable)

    def test_review_file_count_runs_nothing(self) -> None:
        self.assertIsNotNone(review.changed_file_count(self.repo, ["--uncommitted"]))
        self.assert_nothing_ran()

    def test_hardened_status_and_add_run_nothing_even_when_entering_submodules(self) -> None:
        env = gitenv.git_checkout_environment(self.repo)
        for args in (("status", "--porcelain", "--ignore-submodules=none"), ("add", "-u")):
            subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True, env=env)
            self.touch()
        self.assert_nothing_ran()

    def test_saving_a_local_request_runs_nothing(self) -> None:
        store = RequestStore(State(self.ws.base / "request-state"))
        for include_untracked in (False, True):
            store.create(
                self.repo, "projects/app", local=True, include_untracked=include_untracked, profiles=("team-a",)
            )
            self.touch()
        self.assert_nothing_ran()

    def test_a_submodule_reusing_a_trusted_driver_name_keeps_the_persons_filter(self) -> None:
        """The person's global filter still cleans the parent's files; the submodule's version of it never runs."""
        script = self.ws.base / "persons-filter"
        script.write_text("#!/bin/sh\nsed s/raw/cleaned/\n", encoding="utf-8")
        script.chmod(0o700)
        Path(os.environ["GIT_CONFIG_GLOBAL"]).write_text(
            f'[filter "embedded"]\n\tclean = {script}\n\trequired\n', encoding="utf-8"
        )
        (self.repo / ".gitattributes").write_text("*.dat filter=embedded\n", encoding="utf-8")
        (self.repo / "parent.dat").write_text("raw\n", encoding="utf-8")
        env = gitenv.git_checkout_environment(self.repo)
        added = subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=False, capture_output=True, env=env)
        self.assertEqual(added.returncode, 0, added.stderr)
        staged = _plain_git(self.repo, "show", ":parent.dat").stdout
        self.assertEqual(staged, b"cleaned\n")
        overrides = {
            env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))
        }
        self.assertEqual(overrides["filter.embedded.required"], "true")
        # An empty `process` would make Git skip the person's `clean`.
        self.assertNotIn("filter.embedded.process", overrides)
        self.assertEqual(overrides["filter.deep.clean"], "")
        self.assert_nothing_ran()

    def test_a_trusted_filter_that_cannot_run_is_refused_not_skipped(self) -> None:
        """Git cannot unset a submodule's `process`, which hides the person's `clean`; nothing is saved unfiltered."""
        Path(os.environ["GIT_CONFIG_GLOBAL"]).write_text('[filter "embedded"]\n\tclean = cat\n', encoding="utf-8")
        (self.repo / ".gitattributes").write_text("*.dat filter=embedded\n", encoding="utf-8")
        (self.repo / "parent.dat").write_text("raw\n", encoding="utf-8")
        self.git(self.repo / "embedded", "config", "filter.embedded.process", str(self.ws.base / "filter"))
        env = gitenv.git_checkout_environment(self.repo)
        added = subprocess.run(["git", "-C", str(self.repo), "add", "parent.dat"], capture_output=True, env=env)
        self.assertNotEqual(added.returncode, 0)
        self.assertIn(b"clean filter 'embedded' failed", added.stderr)
        self.assert_nothing_ran()

    def test_a_submodule_config_git_cannot_read_fails_closed(self) -> None:
        with (self.repo / ".git" / "modules" / "absorbed" / "modules" / "deep" / "config").open("a") as config:
            config.write("[broken\n")
        with self.assertRaises(subprocess.CalledProcessError):
            gitenv.git_checkout_environment(self.repo)
        with self.assertRaisesRegex(ConfigError, "filter commands cannot be disabled"):
            request_store._working_file_environment(self.repo)
        self.assertIsNone(review.changed_file_count(self.repo, ["--uncommitted"]))
        self.assert_nothing_ran()

    def test_a_submodule_git_cannot_enter_is_skipped(self) -> None:
        shutil.rmtree(self.repo / "embedded" / ".git")
        drivers = gitenv.untrusted_filter_drivers(self.repo, gitenv.git_checkout_environment())
        self.assertEqual(sorted(drivers), ["absorbed", "deep"])

    def test_a_submodule_that_leads_back_to_a_read_folder_stops(self) -> None:
        head = _plain_git(self.repo, "rev-parse", "HEAD").stdout.decode().strip()
        (self.repo / "loop").symlink_to(".")
        self.assertEqual(
            _plain_git(self.repo, "update-index", "--add", "--cacheinfo", f"160000,{head},loop").returncode, 0
        )
        drivers = gitenv.untrusted_filter_drivers(self.repo, gitenv.git_checkout_environment())
        self.assertEqual(sorted(drivers), sorted(self.NAMES))

    def test_a_driver_two_submodules_define_is_listed_once(self) -> None:
        self.git(self.repo / "embedded", "config", "filter.absorbed.clean", "cat")
        drivers = gitenv.untrusted_filter_drivers(self.repo, gitenv.git_checkout_environment())
        self.assertEqual(sorted(drivers), sorted(self.NAMES))

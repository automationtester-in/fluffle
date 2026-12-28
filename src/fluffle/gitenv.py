"""Git environment for commands that run inside a checkout Fluffle does not own.

Trust model: Fluffle trusts the person's own Git installation, system and global (user) configuration, and the
environment it was started with. It does not trust configuration that travels with or lives inside a reviewed
checkout: `.git/config`, `config.worktree`, every file those include, and the same files of every populated
submodule, at any depth. Such settings can name programs that Git runs on its own (`core.fsmonitor`, hooks, pagers,
credential helpers, transports, signature programs, filter and diff drivers), so every host Git call overrides them
through `GIT_CONFIG_COUNT`, which takes precedence over every config file. Git passes these overrides on to the Git
processes it starts inside submodules, so one environment covers the whole checkout.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterable, Mapping
from pathlib import Path

# GIT_CONFIG_COUNT, which carries the overrides below, arrived in Git 2.31 (after `git config --show-scope` in 2.26).
MINIMUM_GIT_VERSION = (2, 31)
MINIMUM_GIT_TEXT = ".".join(map(str, MINIMUM_GIT_VERSION))

# Settings that let repository configuration start a program during the Git commands Fluffle runs.
HARDENED_GIT_CONFIG: tuple[tuple[str, str], ...] = (
    ("core.fsmonitor", "false"),
    ("core.hooksPath", os.devnull),
    ("core.pager", "cat"),
    ("core.askPass", ""),
    ("credential.helper", ""),
    # Host Git calls never contact a remote, so no transport, proxy, or SSH command can start. A more specific
    # protocol.<name>.allow would win over this one, so GIT_ALLOW_PROTOCOL below closes every protocol by name.
    ("protocol.allow", "never"),
    ("gc.auto", "0"),
    ("maintenance.auto", "false"),
    # Git does not check the pack names in this index, so it could name a pack of another repository.
    ("core.multiPackIndex", "false"),
    # Fluffle never signs or checks signatures, so `log.showSignature` and signing settings start no program.
    ("log.showSignature", "false"),
    ("gpg.program", "false"),
    ("gpg.ssh.program", "false"),
    ("gpg.x509.program", "false"),
    ("commit.gpgSign", "false"),
    ("tag.gpgSign", "false"),
    # Commands that honour this never enter submodules. `status` and `add` still do; see untrusted_filter_drivers.
    ("submodule.recurse", "false"),
)
# An empty GIT_ALLOW_PROTOCOL allows no transport and makes Git ignore every protocol setting.
HARDENED_GIT_ENVIRONMENT = {"GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}
# Configuration scopes that come from the checkout rather than from the person running Fluffle.
UNTRUSTED_SCOPES = frozenset({"local", "worktree"})


def with_git_config(env: Mapping[str, str], settings: Iterable[tuple[str, str]]) -> dict[str, str]:
    """Append settings after any inherited GIT_CONFIG_COUNT entries, so these win over every config file."""
    result = dict(env)
    try:
        count = max(int(result.get("GIT_CONFIG_COUNT", "0") or "0"), 0)
    except ValueError:
        count = 0
    for key, value in settings:
        result[f"GIT_CONFIG_KEY_{count}"] = key
        result[f"GIT_CONFIG_VALUE_{count}"] = value
        count += 1
    result["GIT_CONFIG_COUNT"] = str(count)
    return result


def harden(env: Mapping[str, str]) -> dict[str, str]:
    """An environment whose Git commands ignore repository-configured programs."""
    return with_git_config({**env, **HARDENED_GIT_ENVIRONMENT}, HARDENED_GIT_CONFIG)


def git_version() -> tuple[int, int] | None:
    """The installed Git's major and minor version, or None when Git cannot report one."""
    try:
        out = subprocess.run(
            ["git", "--version"], capture_output=True, text=True, check=True, timeout=30, env=harden(os.environ)
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"(\d+)\.(\d+)", out)
    return (int(match.group(1)), int(match.group(2))) if match else None


def _run_git(args: list[str], env: Mapping[str, str]) -> bytes:
    return subprocess.run(args, capture_output=True, check=True, timeout=60, env=dict(env)).stdout


def git_path(repo: Path, name: str, env: Mapping[str, str]) -> str:
    """Where Git keeps this file or folder of a repository, exactly: a path can hold spaces and any character."""
    command = ["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-path", name]
    return os.fsdecode(_run_git(command, env).removesuffix(b"\n"))


def quoted_git_path(path: str) -> str:
    """A path as one entry of a list that Git reads, where a line end or a separator would start another entry."""
    escaped = path.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + re.sub(r"[\x00-\x1f\x7f]", lambda found: f"\\{ord(found[0]):03o}", escaped) + '"'


_GIT_ESCAPES = {b"a": b"\a", b"b": b"\b", b"f": b"\f", b"n": b"\n", b"r": b"\r", b"t": b"\t", b"v": b"\v"}


def unquoted_git_path(name: bytes) -> str:
    """A path as Git prints it, which is in C-style quotes only when it holds a special character."""
    if name.startswith(b'"'):

        def plain(found: re.Match[bytes]) -> bytes:
            code = found[1]
            return bytes([int(code, 8) & 0xFF]) if len(code) == 3 else _GIT_ESCAPES.get(code, code)

        name = re.sub(rb"\\([0-7]{3}|.)", plain, name[1:-1])
    return name.decode("utf-8", "surrogateescape")


def _filter_config(git: list[str], env: Mapping[str, str], *options: str) -> list[tuple[str, str]]:
    """Each filter setting Git sees from one repository, as (scope, entry)."""
    proc = subprocess.run(
        [*git, "config", "-z", "--show-scope", *options, "--get-regexp", r"^filter\."],
        capture_output=True,
        check=False,
        timeout=60,
        env=dict(env),
    )
    # Exit status 1 means no filter settings exist.
    if proc.returncode not in (0, 1):
        raise subprocess.CalledProcessError(proc.returncode, proc.args, proc.stdout, proc.stderr)
    fields = proc.stdout.decode(errors="surrogateescape").split("\0")
    return list(zip(fields[0::2], fields[1::2], strict=False))


def _checkout_filter_drivers(git: list[str], env: Mapping[str, str]) -> dict[str, set[str]]:
    """Filter drivers that one repository's own configuration (local or worktree) changes, and the keys it sets."""
    drivers: dict[str, set[str]] = {}
    for scope, name in _filter_config(git, env, "--name-only"):
        driver, _, key = name.removeprefix("filter.").rpartition(".")
        if scope in UNTRUSTED_SCOPES and driver:
            drivers.setdefault(driver, set()).add(key)
    return drivers


def _trusted_filter_settings(repo: Path, env: Mapping[str, str]) -> dict[str, str]:
    """Filter settings from outside the checkout: the person's system, global, and command-line configuration."""
    settings: dict[str, str] = {}
    git = ["git", "-C", str(repo)]
    for scope, entry in _filter_config(git, env):
        if scope not in UNTRUSTED_SCOPES:
            # A key without `=` has no value separator and means true.
            name, separator, value = entry.partition("\n")
            settings[name] = value if separator else "true"
    return settings


def _populated_submodules(git: list[str], env: Mapping[str, str]) -> list[Path]:
    """Working folders of the submodules Git would enter from this repository.

    Git enters a submodule recorded in the index (a gitlink) only when its `.git` resolves to a repository, and
    then runs there with `GIT_DIR=.git`. `--resolve-git-dir` is that same check. Paths are taken from the
    repository's own work tree, which its configuration may move.
    """
    top = Path(os.fsdecode(_run_git([*git, "rev-parse", "--show-toplevel"], env).removesuffix(b"\n")))
    folders = []
    for entry in _run_git([*git, "ls-files", "--stage", "-z", "--full-name", "--", ":/"], env).split(b"\0"):
        if entry.startswith(b"160000 "):
            folder = top / os.fsdecode(entry.partition(b"\t")[2])
            # Git finds the folder that a relative `gitdir:` starts from by the last "/", also on Windows.
            resolved = subprocess.run(
                ["git", "rev-parse", "--resolve-git-dir", (folder / ".git").as_posix()],
                capture_output=True,
                check=False,
                timeout=60,
                env=dict(env),
            )
            if resolved.returncode == 0:
                folders.append(folder)
    return folders


def untrusted_filter_drivers(repo: Path, env: Mapping[str, str]) -> dict[str, set[str]]:
    """Filter drivers that the checkout's own configuration, or any submodule's, changes, and the keys they set.

    `git status` and `git add` start Git inside each populated submodule, where that submodule's `.git/modules/...`
    config (or an embedded `.git` folder) applies. The submodule's own config is read, never run: no
    `git submodule foreach`. Each folder is read once, so a submodule that points back at a parent stops.
    """
    drivers: dict[str, set[str]] = {}
    pending: list[tuple[Path, tuple[str, ...]]] = [(Path(repo), ())]
    seen: set[Path] = set()
    while pending:
        folder, extra = pending.pop()
        key = folder.resolve()
        if key in seen:
            continue
        seen.add(key)
        git = ["git", "-C", str(folder), *extra]
        for driver, keys in _checkout_filter_drivers(git, env).items():
            drivers.setdefault(driver, set()).update(keys)
        pending.extend((submodule, ("--git-dir=.git",)) for submodule in _populated_submodules(git, env))
    return drivers


def _filter_overrides(driver: str, keys: set[str], trusted: Mapping[str, str]) -> list[tuple[str, str]]:
    """Settings that replace a checkout's version of one filter driver with the person's own, or with nothing."""
    values = {
        key: trusted.get(f"filter.{driver}.{key}", default)
        for key, default in (("clean", ""), ("smudge", ""), ("process", ""), ("required", "false"))
    }
    if values["clean"] and not values["process"]:
        # Git reads an empty `process` as set and then skips `clean`, so leave it unset when the checkout does.
        # When the checkout sets it, Git cannot run the person's filter: make it refuse the file, not save it raw.
        if "process" in keys:
            values["required"] = "true"
        else:
            del values["process"]
    return [(f"filter.{driver}.{key}", value) for key, value in values.items()]


def clean_git_environment() -> dict[str, str]:
    """The current environment without repository-locating variables inherited from a hook or wrapper.

    Otherwise `git -C <path>` can still act on another checkout through GIT_DIR or GIT_WORK_TREE.
    """
    env = os.environ.copy()
    for name in tuple(env):
        if (
            name.startswith("GIT_DIR")
            or name.startswith("GIT_WORK_TREE")
            or name
            in {
                "GIT_INDEX_FILE",
                "GIT_COMMON_DIR",
                "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                "GIT_PREFIX",
                "GIT_CEILING_DIRECTORIES",
                "GIT_DISCOVERY_ACROSS_FILESYSTEM",
            }
        ):
            env.pop(name)
    return env


def git_checkout_environment(repo: Path | None = None) -> dict[str, str]:
    """The clean environment, hardened against programs named by repository configuration.

    With `repo`, filter drivers from that checkout's configuration, and from its submodules' configuration, are
    overridden too, for commands that read working files (`status`, `add`, `diff` against the worktree), which would
    otherwise run their clean commands. A driver the person also defines (Git LFS, for example) keeps the person's
    own values, so a submodule reusing its name cannot change how the parent's files are read. Others are disabled.
    Several override values are empty strings, so pass the result as `env=`. Never copy it into `os.environ`:
    Windows deletes a variable set to an empty value, and Git then fails on the missing GIT_CONFIG_VALUE_<n>.
    """
    env = harden(clean_git_environment())
    if repo is None:
        return env
    drivers = untrusted_filter_drivers(repo, env)
    if not drivers:
        return env
    trusted = _trusted_filter_settings(repo, env)
    return with_git_config(
        env, [setting for driver, keys in drivers.items() for setting in _filter_overrides(driver, keys, trusted)]
    )


def populated_submodules(repo: Path) -> list[Path]:
    """Working folders of the submodules Git would enter from this checkout, read with the hardened environment."""
    return _populated_submodules(["git", "-C", str(repo)], env=git_checkout_environment())

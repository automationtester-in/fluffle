"""Choose a repository, enforce the hourly allowance, run one review, and record it."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from threading import Event
from typing import Any, NamedTuple, TextIO

from fluffle import __version__, docker, onboard, policy
from fluffle.config import (
    Config,
    ConfigError,
    _escape_powershell_quotes,
    contained_path,
    settings_command,
    spelled_on_disk,
)
from fluffle.gitenv import git_checkout_environment, populated_submodules
from fluffle.state import REQUEST_ID_RE, State, make_request_id, open_regular, utc_iso

EXIT_OK = 0
EXIT_QUOTA = 75  # EX_TEMPFAIL: the profile's hourly allowance is used up
EXIT_FAIL = 1
EXIT_INTERRUPTED = 130
EXIT_RATE_LIMITED = 76  # CodeRabbit's own plan limit refused the review; no Fluffle slot was used

_WAIT_UNITS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}
DEFAULT_MAX_FILES = 150  # CodeRabbit rejects larger reviews
API_KEY_ENV = "FLUFFLE_CODERABBIT_API_KEY"
PROCESS_LIST_WARNING = (
    "warning: CodeRabbit receives the API key on its command line inside the container, so other users of this "
    "machine can see it in the process list while the review runs. On a shared machine, use `fluffle login PROFILE` "
    "to sign in with a browser instead."
)


def aggregate_exit_codes(codes: Iterable[int], *, default: int = EXIT_OK) -> int:
    """Return interruption first, then the highest failure code for this invocation."""
    outcomes = tuple(codes)
    if not outcomes:
        return default
    if EXIT_INTERRUPTED in outcomes:
        return EXIT_INTERRUPTED
    return max((code for code in outcomes if code != EXIT_OK), default=EXIT_OK)


@dataclass(frozen=True)
class Selection:
    repo: Path
    rel: str
    profile: str


def select_repo(config: Config, repo_arg: str, profile_override: str | None = None) -> Selection:
    # The shared lookup: absolute as-is, else from the current directory if it exists there, else from the root.
    repo = contained_path(config.root, onboard.locate_repo(config.root, repo_arg, Path.cwd()))
    if repo is None:
        raise ConfigError(f"repository must be inside the configured root: {config.root}")
    if not repo.is_dir():
        raise ConfigError(f"repository path does not exist: {repo_arg}")
    dot_git = repo / ".git"
    if not (dot_git.is_dir() or dot_git.is_file()):
        raise ConfigError(f"not a Git repository: {repo}")
    rel = onboard.repository_key(config, repo)
    mapping = config.repos.get(rel)
    if mapping is None and not profile_override:
        raise ConfigError(
            f"repository '{rel}' has no profile mapping in {config.config_file}. "
            f"Map it with `{settings_command(config.config_file, 'map REPO PROFILE')}`, "
            "or pass --profile NAME for this run."
        )
    profile = profile_override or mapping.profile
    config.profile(profile)  # raises for unknown names
    return Selection(repo=repo, rel=rel, profile=profile)


def reject_state_inside_checkout(state: State, repo: Path) -> None:
    """Refuse a checkout that holds the state folder, which keeps every profile's sign-in and API key files.

    The runner mounts the checkout, so those files would be readable inside the container, and part of an
    `--uncommitted` review unless Git ignores them. Saved requests use the same rule.
    """
    if state.root.resolve().is_relative_to(repo.resolve()):
        raise ConfigError(
            f"The Fluffle state folder {state.root} is inside {repo}, so the runner would see every profile's "
            "sign-in. Move the state folder outside the repository (the `state` setting in config.toml, or "
            "--state-dir), then retry. No container was started."
        )


def git_common_dir(repo: Path, root: Path) -> Path | None:
    """The Git metadata directory a checkout may mount read-only, or None (see admit_metadata)."""
    return admit_metadata(repo, root).mount


# Folders at the top of a Git directory that people do link elsewhere, such as shared hooks and LFS storage. Fluffle's
# Git calls run no hooks and read no history there. `modules` holds the submodules' own Git directories.
_LINKS_ALLOWED = frozenset({"hooks", "info", "lfs", "modules"})
_WINDOWS_JUNCTION = 0xA0000003
_LONGEST_REF = 4096
_LONGEST_POINTER = 65536  # longer than any path the supported systems accept
_FREE_TEXT = frozenset({"description", "locked"})  # a repository's description, and why a worktree is locked


def _is_link(path: str) -> bool:
    """True for a symbolic link, and for a Windows directory junction, which os.path.islink does not report."""
    try:
        found = os.lstat(path)
    except FileNotFoundError:
        return False  # Git removed it meanwhile, such as a lock file
    return stat.S_ISLNK(found.st_mode) or getattr(found, "st_reparse_tag", 0) == _WINDOWS_JUNCTION


def _can_block(path: str) -> bool:
    """True for a named pipe or a device, which can hold up any Git command that opens it.

    A socket cannot be opened as a file, so it fails at once. Git's file monitor keeps one here.
    """
    try:
        mode = os.stat(path).st_mode
    except FileNotFoundError:
        return False
    return not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISSOCK(mode))


def _open_ref(path: str, flags: int) -> int:
    # A file can become a FIFO or a link between the directory walk and open.
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))


def _leaves_refs(path: str, *, in_refs: bool = False) -> bool:
    """Refuse special files under refs/ and symbolic refs that lead outside it."""
    if not os.path.isfile(path):
        # A socket at the top level can belong to Git's file monitor. Nothing but files belongs under refs/.
        return in_refs and os.path.lexists(path)
    try:
        stream = open(path, "rb", opener=_open_ref)
    except FileNotFoundError:
        return False  # Git removed it between the file check and open.
    with stream as ref:
        if not stat.S_ISREG(os.fstat(ref.fileno()).st_mode):
            return True
        if ref.read(4) != b"ref:":
            return False
        target = ref.read(_LONGEST_REF + 1)
    if len(target) > _LONGEST_REF:
        return True  # no real ref is this long, and the file may be too large to read
    target = target.strip()
    return not _names_a_branch(os.fsdecode(target))


def _names_a_branch(target: str) -> bool:
    """True for a name inside refs/. HEAD as a link to such a name is an old but valid way to write it."""
    return target.startswith("refs/") and ".." not in target


def _refuse_unreadable(error: OSError) -> None:
    if not isinstance(error, FileNotFoundError):  # Git may remove an empty folder meanwhile
        raise error


def _borrows_history(gitdir: Path) -> bool:
    """True when a Git directory can take history or settings from outside itself.

    It allows what is known to be harmless instead of listing what is not: no link anywhere, no objects or refs kept
    in another place, and no symbolic ref outside refs/. It also refuses a file that would hold Git up. A folder that
    cannot be listed raises, so the checkout is refused.
    """
    if os.path.lexists(gitdir / "commondir") or _is_link(str(gitdir)):
        return True
    # Another repository's objects are what makes its content readable here, however a ref comes to name them.
    if os.path.lexists(gitdir / "objects" / "info" / "alternates"):
        return True
    for folder, folders, files in os.walk(gitdir, onerror=_refuse_unreadable):
        top = folder == str(gitdir)
        if top:
            folders[:] = [name for name in folders if name not in _LINKS_ALLOWED]
            files = [name for name in files if name not in _LINKS_ALLOWED]
        inside = Path(folder).relative_to(gitdir).parts
        linked_head = False
        for name in (*folders, *files):
            path = os.path.join(folder, name)
            if _is_link(path):
                if not (top and name == "HEAD" and _names_a_branch(os.readlink(path))):
                    return True
                linked_head = True  # Its target is checked under refs/. Do not follow the link when reading files.
            elif _can_block(path):
                return True
        # A linked worktree keeps refs of its own in worktrees/NAME. Other folders hold data, such as saved conflict
        # resolutions, that no ref can name, because every symbolic ref must stay in refs/. Some disks ignore case.
        inside = tuple(part.casefold() for part in inside)
        place = inside[2:] if inside[:1] == ("worktrees",) and len(inside) > 1 else inside
        if place and place[0] != "refs":
            continue
        for name in files:
            if linked_head and name == "HEAD":
                continue
            text = not place and (name.endswith("MSG") or name in _FREE_TEXT)  # such as COMMIT_EDITMSG
            if not text and _leaves_refs(os.path.join(folder, name), in_refs=bool(place)):
                return True
    # Links are allowed in these two, but Git still reads files there, such as info/exclude and a submodule's HEAD.
    # A linked folder is not entered here. If a submodule uses it, that submodule's own admission checks it.
    if any(
        _can_block(os.path.join(folder, name))
        for top in ("info", "modules")
        for folder, _folders, files in os.walk(gitdir / top, onerror=_refuse_unreadable)
        for name in files
    ):
        return True
    # Newer Git versions accept the address of another folder here. Read it only now that config is known to be a file.
    storage = _own_setting(gitdir, "config", "extensions.refStorage")
    return storage is not None and storage.lower() not in ("files", "reftable")


def _git_opens(repo: Path, expected: Path, admin: Path) -> bool:
    """True when Git itself uses the directory that was checked, or cannot open the checkout at all.

    Git may read a path or a damaged directory in another way than Fluffle does, so its own answer decides.
    """
    own, common = (
        _git_exact(repo, "rev-parse", "--path-format=absolute", which) for which in ("--git-dir", "--git-common-dir")
    )
    if own is None or common is None:
        return own is common  # when Git cannot open it at all, nothing can be read from it
    return _same_folder(Path(common), expected) and _same_folder(Path(own), admin)


def _own_setting(gitdir: Path, file: str, name: str, *options: str) -> str | None:
    """A setting from one file of a Git directory, exactly as written there.

    Git runs outside the checkout: inside it, a repository Git cannot open would look like a missing setting.
    """
    return _git_exact(Path(gitdir.anchor), "config", "--file", str(gitdir / file), *options, "--get", name)


def _same_folder(first: Path, second: Path) -> bool:
    """One folder on disk, whatever the spelling or letter case of its path. A missing folder is never the same."""
    return first.is_dir() and os.path.samefile(first, second)


def _reads_other_files(repo: Path) -> bool:
    """True when the checkout's own core.worktree makes Git work on another folder's files."""
    top = _git_exact(repo, "rev-parse", "--show-toplevel")
    return top is not None and not _same_folder(Path(top), repo)


def _belongs_elsewhere(repo: Path, gitdir: Path) -> bool:
    """True unless a separate Git directory's own settings name this checkout, and nothing in it says otherwise.

    A .git folder belongs to the folder that holds it, and a bare repository has no checkout. Git records the
    checkout only for a submodule, in core.worktree. For `git init --separate-git-dir` it records nothing, so any
    .git file could claim the directory, and the person names the checkout in fluffle.checkout instead. Git ignores
    that setting, so it also works in the runner, where the checkout has another path.
    """
    # Ask the disk, because it may accept other spellings of the name, such as .GIT.
    if gitdir.name == ".git" or _same_folder(gitdir.parent / ".git", gitdir):
        return True
    claimed = False
    for file in ("config", "config.worktree"):
        if not (gitdir / file).is_file():
            continue
        if _own_setting(gitdir, file, "core.bare", "--type=bool") == "true":
            return True
        for name in ("core.worktree", "fluffle.checkout"):
            checkout = _own_setting(gitdir, file, name)
            if checkout:
                if not _same_folder(gitdir / checkout, repo):
                    return True
                claimed = True
    return not claimed


def _pointer(file: Path) -> str:
    """The text of a .git, gitdir or commondir file as Git reads it: only line ends at its end are dropped."""
    with file.open("rb") as stream:
        data = stream.read(_LONGEST_POINTER + 1)
    if len(data) > _LONGEST_POINTER:
        raise ValueError("oversized Git pointer file")
    data = data.rstrip(b"\r\n")
    if any(byte < 32 for byte in data):
        raise ValueError("control character in a Git pointer file")  # Git never writes one
    return os.fsdecode(data)


def _git_directories(repo: Path, dot_git: Path, *allowed: Path) -> tuple[Path, Path] | None:
    """The common and per-checkout Git directories a .git file names, or None when it cannot be used.

    A linked worktree's metadata must name this checkout's .git file back and lie inside its common directory,
    which is mounted. A separate Git directory is accepted only inside an allowed folder (the configured root, and for a
    submodule also its parent's Git directory), when it has a Git directory's shape and its own settings name this
    checkout. Anything else is refused, because a .git file can name any directory on the host.
    """
    try:
        line = _pointer(dot_git)
        if not line.startswith("gitdir: "):
            return None
        gitdir = (repo / line.removeprefix("gitdir: ")).resolve()
        backlink = gitdir / "gitdir"
        if backlink.is_file():
            # Ask the disk. Python on Windows takes App and app for one path, also where they are two folders. The
            # folder must match too, because one .git file can be hard-linked into several.
            named = gitdir / _pointer(backlink)
            if not (named.is_file() and os.path.samefile(named, dot_git) and _same_folder(named.parent, repo)):
                return None
            # Git cannot use a linked worktree's admin directory without its own HEAD and its commondir file.
            commondir_file = gitdir / "commondir"
            if not ((gitdir / "HEAD").is_file() and commondir_file.is_file()):
                return None
            common = (gitdir / _pointer(commondir_file)).resolve()
            # The common directory is the repository itself; without HEAD and objects Git cannot use it.
            if not ((common / "HEAD").is_file() and (common / "objects").is_dir()):
                return None
            # Git keeps this metadata at worktrees/NAME inside the repository it belongs to. Anywhere else it is
            # written by hand, and its commondir could name any repository on the host.
            if not _same_folder(gitdir.parent, common / "worktrees") or _borrows_history(common):
                return None
            return common, gitdir
        if not _has_git_shape(gitdir):
            return None
        if (
            not any(_same_folder(parent, folder) for parent in gitdir.parents for folder in allowed)
            or _borrows_history(gitdir)
            or _belongs_elsewhere(repo, gitdir)
        ):
            return None
        return gitdir, gitdir
    except (OSError, RuntimeError, ValueError):
        # ValueError covers undecodable bytes and paths with an embedded NUL; RuntimeError is a symlink loop.
        return None


class MetadataAdmission(NamedTuple):
    """What a launch may rely on: whether the checkout is usable at all, and the Git directory to mount if any."""

    usable: bool
    mount: Path | None
    # The Git directory on disk (device and file number), so that another one put in its place is noticed.
    identity: tuple[int, int] | None = None
    admin_identity: tuple[int, int] | None = None
    # Git enters these on its own, for example to record a submodule's commit in a patch.
    submodules: tuple[MetadataAdmission, ...] = ()
    folder: Path | None = None  # the checkout this describes


def _directory_identity(path: Path) -> tuple[int, int]:
    found = path.stat()
    return found.st_dev, found.st_ino


def _entered_submodules(repo: Path) -> list[Path]:
    """The submodule folders Git enters from an admitted checkout. One reached through a link raises."""
    answer = _git_exact(repo, "rev-parse", "--show-toplevel")
    if answer is None:
        return []  # Git cannot open the checkout, so it enters nothing
    folders = populated_submodules(repo)
    for folder in folders:
        path = Path(answer)
        for part in folder.relative_to(path).parts:
            path /= part
            if _is_link(str(path)):
                raise ValueError("a submodule folder is reached through a link")
    return folders


def admit_metadata(repo: Path, root: Path, parent: Path | None = None) -> MetadataAdmission:
    """Classify the Git metadata of a checkout, and of every submodule Git would enter from it, at any depth.

    One pass decides both usability and the mount. Each checkout is admitted before Git lists its submodules.
    `parent` is the admitted Git directory of the checkout around this one. A linked worktree's main repository, and
    so its submodules' Git directories, may lie outside the root.
    """
    refused = MetadataAdmission(usable=False, mount=None)
    dot_git = repo / ".git"
    try:
        if dot_git.is_dir():
            if not _git_metadata_present(repo) or _borrows_history(dot_git):
                return refused
            mount, admin = None, dot_git
        elif dot_git.is_symlink() or not dot_git.is_file():
            return refused
        else:
            directories = _git_directories(repo, dot_git, root, *(() if parent is None else (parent,)))
            if directories is None:
                return refused
            mount, admin = directories
        common = mount or dot_git
        if not _git_opens(repo, common, admin) or _reads_other_files(repo):
            return refused
        # Git never has such a path in practice, and in a list of paths it could pass for more than one.
        if any(ord(char) < 32 for directory in (common, admin) for char in str(directory.resolve())):
            return refused
        identity = _directory_identity(common)
        admin_identity = identity if admin == common else _directory_identity(admin)
        submodules = tuple(admit_metadata(folder, root, admin) for folder in _entered_submodules(repo))
        if not all(submodule.usable for submodule in submodules):
            return refused
        return MetadataAdmission(True, mount, identity, admin_identity, submodules, repo)
    except (
        OSError,
        RuntimeError,
        ValueError,
        subprocess.SubprocessError,
    ):  # a loop of links, vanished metadata, or a name that is no text
        return refused


def _opens_same_repository(first: Path, second: Path) -> bool:
    """True when Git started in either folder uses the same Git directories, or cannot open a repository in both."""
    for which in ("--git-dir", "--git-common-dir"):
        one, two = (_git_exact(folder, "rev-parse", "--path-format=absolute", which) for folder in (first, second))
        if one is None or two is None:
            if one is not two:
                return False
        elif not _same_folder(Path(one), Path(two)):
            return False
    return True


def _submodule_folders(admission: MetadataAdmission) -> list[Path]:
    """Every admitted submodule's folder, at any depth."""
    return [
        folder
        for submodule in admission.submodules
        for folder in (submodule.folder, *_submodule_folders(submodule))
        if folder is not None
    ]


def _path_inside(folder: Path, checkout: Path) -> str | None:
    """The path of a folder below a checkout, or None when it is elsewhere. The disk decides, not the letter case."""
    for parent in (folder, *folder.parents):
        if _same_folder(parent, checkout):
            return folder.relative_to(parent).as_posix()
    return None


def _selected_checkout(repo: Path, admission: MetadataAdmission, review_args: list[str]) -> Path | None:
    """The admitted checkout that --dir selects: `repo`, or one of its submodules. None means another
    repository, or a folder that is wrong or gone.

    Git's own answer from the selected folder decides. It accepts folders without a .git that only have the parts of a
    repository, in more shapes than are worth listing.
    """
    selected, _problem = _review_directory(repo, review_args)
    if selected is None:  # never fall back to the whole checkout: the folder may have just disappeared
        return None
    try:
        if _same_folder(selected, repo):
            return repo
        for folder in (repo, *_submodule_folders(admission)):
            # A submodule's Git directory opens the submodule too, but it is not one of its folders.
            if _opens_same_repository(selected, folder) and _path_inside(selected, folder) is not None:
                return folder
    except OSError:
        pass  # Git did not answer, for example because it waits for a named pipe
    return None


def metadata_problem(name: str, root: Path) -> str:
    """Why a checkout's Git metadata is refused, and what helps."""
    return (
        f"'{name}', or a submodule in it, has Git metadata that does not link back to it, or that can read from "
        "another place. In a linked "
        "worktree, run `git worktree repair` or use its main checkout. A separate Git directory must be inside the "
        f"root folder {root} and name its checkout: in the checkout, run "
        '`git config fluffle.checkout "$PWD"`. '
        "Refused inside the Git directory are links (except hooks, info, lfs and modules), a "
        "commondir file, a symbolic ref outside refs/, a core.worktree or extensions.refStorage that names another "
        "folder, named pipes and devices, folders that cannot be read, and control characters in its path. "
        "A shared clone (objects/info/alternates) needs its own objects: run `git repack -a -d`, then remove that file."
    )


def _refuse_before_launch(state: State, request_id: str, cancellation: object, message: str) -> int:
    """Refuse a review after it has started waiting, before any container starts.

    A Stop already accepted for this attempt is a cancellation: the coordinator must see EXIT_INTERRUPTED, not a
    configuration error that would be recorded as a failure. Either way the live entry is released.
    """
    stopped = (cancellation is not None and cancellation.is_set()) or state.cancel_requested(request_id)
    state.clear_running(request_id)
    if stopped:
        return EXIT_INTERRUPTED
    raise ConfigError(message)


def _mounts_of(admission: MetadataAdmission) -> list[Path]:
    return [] if admission.mount is None else [admission.mount]


def _git_metadata_present(repo: Path) -> bool:
    """An ordinary checkout's .git directory must hold Git's own structure. A .git file never qualifies here."""
    return _has_git_shape(repo / ".git")


def _has_git_shape(folder: Path) -> bool:
    """The shape Git itself requires: HEAD is a file, objects and refs are directories. config is optional."""
    return (folder / "HEAD").is_file() and (folder / "objects").is_dir() and (folder / "refs").is_dir()


def linked_metadata_is_broken(repo: Path, root: Path) -> bool:
    """True for a .git file whose metadata cannot be used: it does not lead to this checkout's own Git directory."""
    return (repo / ".git").is_file() and not admit_metadata(repo, root).usable


def _git(repo: Path, *args: str, working_files: bool = False) -> str | None:
    """Run Git with hardened config; `working_files` also disables the checkout's filter commands."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
            env=git_checkout_environment(repo if working_files else None),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip()


def _git_exact(folder: Path, *args: str) -> str | None:
    """Git's answer without its line end and otherwise byte for byte, or None when Git refuses.

    A path can hold spaces, line ends and characters outside the system's code page, so nothing is translated. A Git
    that does not start or answer raises, because then nothing is known.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(folder), *args], capture_output=True, timeout=60, env=git_checkout_environment()
        )
    except subprocess.TimeoutExpired as exc:
        raise OSError("Git did not answer in time.") from exc
    return os.fsdecode(proc.stdout.removesuffix(b"\n")) if proc.returncode == 0 else None


def current_branch(repo: Path) -> str:
    return (
        _git(repo, "symbolic-ref", "--quiet", "--short", "HEAD")
        or _git(repo, "rev-parse", "--short", "HEAD")
        or "UNKNOWN"
    )


def strip_separator(args: list[str]) -> list[str]:
    return args[1:] if args[:1] == ["--"] else args


def _type_options(args: list[str]) -> dict:
    """Keep the type flags for evidence. CodeRabbit uses the last -t or --type value."""
    requested = {}
    options = iter(args)
    for arg in options:
        if arg == "--":
            break
        if arg in (
            "--base",
            "--base-commit",
            "--dir",
            "--config",
            "-c",
            "--context",
            "--gate",
            "--remote",
            "--source-branch",
            "--region",
        ):
            next(options, None)
        elif arg in ("--uncommitted", "--committed"):
            requested[arg[2:]] = True
        elif arg in ("--type", "-t"):
            if (value := next(options, None)) is not None:
                requested["type"] = value
        elif arg.startswith("--type="):
            requested["type"] = arg.partition("=")[2]
        elif arg.startswith("-t"):
            # The short form takes the entire suffix, including a leading equals sign.
            requested["type"] = arg[2:]
    return requested


def _review_type(args: list[str]) -> str | None:
    requested = _type_options(args)
    if "uncommitted" in requested:
        return "uncommitted"
    return "committed" if "committed" in requested else requested.get("type")


def changed_file_count(repo: Path, review_args: list[str], checkout: Path | None = None) -> int | None:
    """Best-effort count of files in the scope, used for warnings and estimates.

    `checkout` is the repository that --dir selects, when that is one of the submodules of `repo`.
    """
    selected, problem = _review_directory(repo, review_args)
    if problem:
        return None
    checkout = checkout or repo
    try:
        # Git compares names letter by letter, also on a disk that does not.
        inside = _path_inside(spelled_on_disk(selected.resolve(), repo.resolve()), checkout)
    except (OSError, RuntimeError, ValueError):  # the folder has just disappeared, or a link has replaced it
        return None
    if inside is None:
        return None
    # The separator also keeps Git from taking a revision for a file of that name, such as HEAD.
    paths = ["--"] if inside == "." else ["--", f":(literal){inside}"]
    # CodeRabbit leaves files that are not in Git out unless this flag is there.
    untracked = "--include-untracked" in review_args
    scope = _review_type(review_args)
    # A submodule's uncommitted edits are outside CodeRabbit's scope, so Git need not run inside submodules.
    submodules = "--ignore-submodules=dirty"
    if scope == "uncommitted":
        files = f"--untracked-files={'all' if untracked else 'no'}"
        rows = _git_names(checkout, "status", "--porcelain=v1", "--find-renames", files, submodules, "-z", *paths)
        if rows is None:
            return None
        # Each row starts with two status letters and a space. The earlier name of a renamed or copied file follows as
        # its own row. A file can have two rows, deleted and not in Git.
        listed = iter(rows)
        return len({(row[3:], next(listed) if set(row[:2]) & set(b"RC") else None)[0] for row in listed})
    commit = _flag_value(review_args, "--base-commit")
    if commit is not None:
        commit = _resolve_base_commit(checkout, commit)
    elif base := _flag_value(review_args, "--base"):
        commit = _resolve_base_commit(checkout, base) or _resolve_base_commit(checkout, f"origin/{base}")
    if commit is None:
        return None
    diff = ["diff", "--name-only", "--find-renames", "--no-ext-diff", "--no-textconv", submodules, "-z", commit]
    if scope == "committed":
        names = _git_names(checkout, *diff, "HEAD", *paths)
        return None if names is None else len(names)
    # Without a scope, CodeRabbit reviews local edits together with the commits.
    names = _git_names(checkout, *diff, *paths)
    new = _git_names(checkout, "ls-files", "--others", "--exclude-standard", "-z", *paths) if untracked else []
    return None if names is None or new is None else len({*names, *new})


def _git_names(repo: Path, *args: str) -> list[bytes] | None:
    """What a Git command that reads working files lists with -z. A name can hold any other character."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            check=True,
            timeout=60,
            env=git_checkout_environment(repo),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.split(b"\0")[:-1]


def _attached_type(arg: str) -> str | None:
    """Extract an attached short type for replay. Replay handles equals forms separately."""
    return arg[2:] if arg.startswith("-t") and arg[2:3] not in ("", "=") else None


def _flag_value(args: list[str], flag: str) -> str | None:
    """The value of ``--flag VALUE`` or ``--flag=VALUE`` in a pass-through argument list."""
    for index, arg in enumerate(args):
        if arg == flag and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
    return None


def _resolves(repo: Path, ref: str) -> bool:
    return _resolve_base_commit(repo, ref) is not None


def _resolve_base_commit(repo: Path, ref: str) -> str | None:
    """Resolve a revision as an operand, never as a Git option."""
    return _git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}")


# Windows takes these for a separator and a drive, never for a part of a folder's name. The Linux runner takes both
# for letters, so the two would look for different folders.
_NOT_IN_FOLDER_NAMES = "\\:" if os.name == "nt" else ""


def _stays_in_mount(repo: Path, parts: tuple[str, ...]) -> bool:
    """True when the runner, which sees only the checkout at /repo, can follow this path as the host does.

    There, the checkout's own name, its parent and absolute link targets lead somewhere else or nowhere. A checkout
    that is itself named "repo" is treated like any other.
    """
    pending, here, links = list(reversed(parts)), [], 0
    while pending:
        part = pending.pop()
        if part == "..":
            if not here:
                return False
            here.pop()
            continue
        step = repo.joinpath(*here, part)
        if not _is_link(str(step)):
            here.append(part)
            continue
        target = Path(os.readlink(step))
        links += 1
        if target.anchor or links > 40:  # Linux gives up there too; a link that changes meanwhile can form a loop
            return False
        pending.extend(reversed(target.parts))
    return True


def _review_directory(repo: Path, review_args: list[str]) -> tuple[Path | None, str | None]:
    """Resolve --dir using the same /repo-relative rules used by the runner."""
    directory = _flag_value(review_args, "--dir")
    if directory is None and "--dir" not in review_args:
        return repo, None
    if not directory or (directory.startswith("-") and f"--dir={directory}" not in review_args):
        return None, "Pass a folder after --dir. If its name starts with a dash, use --dir=NAME."
    if sum(arg == "--dir" or arg.startswith("--dir=") for arg in review_args) > 1:
        return None, "Pass --dir only once. Fluffle checks one folder, and CodeRabbit could review another."
    if any(char in directory for char in _NOT_IN_FOLDER_NAMES):
        return None, "Pass --dir as a path below the checkout with / between folder names, such as --dir src/part."
    mount = PurePosixPath("/repo")
    try:
        relative = (mount / directory).relative_to(mount)
        selected = repo.joinpath(*relative.parts).resolve()
        selected.relative_to(repo.resolve())
        # Resolving drops "gone/.." from a path, but Git and the runner would look for that folder.
        steps = [repo.joinpath(*relative.parts[:depth]) for depth in range(1, len(relative.parts) + 1)]
        exists = all(step.is_dir() for step in (*steps, selected))
        reachable = not exists or _stays_in_mount(repo, relative.parts)
    except (OSError, RuntimeError, ValueError):
        return None, "--dir must resolve to a directory inside the mounted repository (/repo)."
    if not reachable:
        return None, (
            f"Review directory '{directory}' leaves the checkout on the way, through '..' or a link, and the runner "
            "sees only the checkout. Pass the folder's own path inside the mounted repository (/repo)."
        )
    if not exists:
        return None, f"Review directory '{directory}' does not exist inside the mounted repository (/repo)."
    return selected, None


def _automatic_local_base(args: list[str]) -> bool:
    return (
        _review_type(args) == "uncommitted"
        and _flag_value(args, "--base") is None
        and _flag_value(args, "--base-commit") is None
    )


def pin_uncommitted_base(repo: Path, review_args: list[str]) -> list[str]:
    """Review local edits in a checkout with no fetched remote against its own HEAD.

    CodeRabbit resolves the base for ``--uncommitted`` from the remote's default branch, so a
    disposable or local-only copy has none. Pinning ``--base-commit`` to HEAD reviews exactly the
    working-tree changes. Nothing is written to the repository.
    """
    if not _automatic_local_base(review_args):
        return review_args
    selected, problem = _review_directory(repo, review_args)
    if problem is not None or selected is None:
        return review_args
    if _git(selected, "for-each-ref", "--count=1", "--format=%(refname)", "refs/remotes/origin/") not in (None, ""):
        return review_args
    head = _git(selected, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    if not head:
        return review_args
    print(f"note: no fetched remote, so local edits are reviewed against HEAD {head[:12]}.", file=sys.stderr)
    return [*review_args, "--base-commit", head]


def base_problem(repo: Path, review_args: list[str]) -> str | None:
    """Why CodeRabbit cannot resolve a base for this scope, or None when it can.

    CodeRabbit diffs the review against a base. An explicit ``--base-commit`` must be in the
    clone, an explicit ``--base`` must be a local branch or ``origin/<branch>``, and
    ``--uncommitted`` needs a fetched remote because CodeRabbit resolves the default branch
    from the remote. That last case fails only after a slot is spent, so it is checked first.
    """
    repo, problem = _review_directory(repo, review_args)
    if problem is not None:
        return problem
    assert repo is not None

    commit = _flag_value(review_args, "--base-commit")
    if commit is not None:
        if _resolve_base_commit(repo, commit) is None:
            return (
                f"base commit '{commit}' is not in this repository. Fetch it first, or pass a commit that exists here."
            )
        return None
    base = _flag_value(review_args, "--base")
    if base is not None:
        if _resolves(repo, base) or _resolves(repo, f"origin/{base}"):
            return None
        return (
            f"base branch '{base}' is neither a local branch nor origin/{base}. "
            "Fetch it first, or pass --base-commit <sha>."
        )
    if _review_type(review_args) != "uncommitted":
        return None
    if _git(repo, "for-each-ref", "--count=1", "--format=%(refname)", "refs/remotes/origin/") in (None, ""):
        return (
            "this repository has no fetched remote, so CodeRabbit cannot resolve a base for "
            "--uncommitted. Add a remote and fetch it, or pass --base-commit <sha>."
        )
    return None


def _checked_key(text: str, source: str) -> str:
    key = text.strip()
    if not key:
        raise ConfigError(f"{source} is empty. Put the CodeRabbit API key in it, or omit it to use the saved sign-in.")
    if any(ch.isspace() or not ch.isprintable() for ch in key):
        raise ConfigError(f"{source} must hold one CodeRabbit API key on a single line. Fix it and run again.")
    return key


def read_api_key(path: str | None, stdin: TextIO | None = None) -> str | None:
    """Read the review API key from a file, standard input (``-``), or the environment.

    Returns None when no key is configured, so the profile's saved sign-in is used.
    """
    if path == "-":
        return _checked_key((stdin or sys.stdin).read(), "The API key on standard input")
    if path is not None:
        try:
            text = Path(path).expanduser().read_text(encoding="utf-8")
        except FileNotFoundError:
            raise ConfigError(
                f"API key file '{path}' does not exist. Check the path, or pass --api-key-file - to read the key "
                "from standard input."
            ) from None
        except (OSError, UnicodeError) as exc:
            reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else "it is not readable text"
            raise ConfigError(
                f"Could not read API key file '{path}': {reason}. "
                "Make it a readable UTF-8 file that holds only the key."
            ) from None
        return _checked_key(text, f"API key file '{path}'")
    value = os.environ.get(API_KEY_ENV)
    return None if value is None else _checked_key(value, API_KEY_ENV)


def reject_inline_api_key(args: list[str], where: str = "") -> None:
    """Refuse CodeRabbit's ``--api-key`` in review arguments: the key would land in shell history and ``ps``."""
    if any(arg == "--api-key" or arg.startswith("--api-key=") for arg in args):
        raise ConfigError(
            f"{where}--api-key is not supported: the key would stay where it was typed (shell history or a jobs "
            "file) and show in the process list. "
            f"Use --api-key-file PATH, --api-key-file - (standard input), or the {API_KEY_ENV} environment "
            "variable. No container was started."
        )


def host_shares_process_list() -> bool:
    """True when containers run on this machine's own kernel, so their command lines appear in its ``ps``.

    Docker Desktop on macOS and Windows runs containers in a separate virtual machine.
    """
    return sys.platform.startswith("linux")


def warn_api_key_exposure(api_key: str | None) -> None:
    """Say, once per command, that a review key is visible in the process list on a Linux host."""
    if api_key is not None and host_shares_process_list():
        print(PROCESS_LIST_WARNING, file=sys.stderr)


def redact_command(cmd: list[str]) -> list[str]:
    """Hide the value of --api-key wherever it appears, so printed commands never show a key (defence in depth)."""
    out: list[str] = []
    hide_next = False
    for tok in cmd:
        if hide_next:
            out.append("<redacted>")
            hide_next = False
        elif tok == "--api-key":
            out.append(tok)
            hide_next = True
        elif tok.startswith("--api-key="):
            out.append("--api-key=<redacted>")
        else:
            out.append(tok)
    return out


def format_command(cmd: list[str]) -> str:
    safe = redact_command(cmd)
    return shlex.join(safe) if os.name == "posix" else subprocess.list2cmdline(safe)


def _stop_command_text(cmd: list[str]) -> str:
    """Render a command the user will paste into their own shell, quoting each argument for it."""
    # PowerShell reads a bare '&' in a path as an operator, and shlex quoting is not PowerShell syntax.
    # Single-quoted literals keep every argument intact there. PowerShell also treats the curly single
    # quotes (U+2018-U+201B) as delimiters, so each of them is doubled as well as the ASCII apostrophe.
    return (
        format_command(cmd)
        if os.name == "posix"
        else "& " + " ".join("'" + _escape_powershell_quotes(part) + "'" for part in redact_command(cmd))
    )


def _runner_metadata(log_path: Path) -> dict[str, str]:
    """Read runner metadata emitted before the provider's output."""
    metadata = {}
    try:
        with log_path.open(encoding="utf-8", errors="replace") as log:
            for line in log:
                label, _, value = line.rstrip("\n").partition(": ")
                if label == "Review CLI version" and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
                    metadata["cli_version"] = value
                elif label == "Review head" and re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", value):
                    metadata["head_commit"] = value
                elif label == "Review checkout":
                    metadata["branch"] = value.strip()
                    break
    except OSError:
        pass
    return metadata


def _is_regular(path: Path) -> bool:
    """True for a file itself. A review's container could leave a link in its report folder."""
    return path.is_file() and not _is_link(str(path))


def _review_account(path: Path) -> str | None:
    try:
        with open_regular(path) as stream:
            value = stream.read(520).decode("utf-8", "replace")
        path.unlink()
    except OSError:
        return None
    match = re.fullmatch(r"\s*Account\s*:\s*([^\n]+)\s*", value, re.IGNORECASE)
    if match is None:
        return None
    account = match[1].strip()
    email = re.search(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", account)
    if email is not None:
        return email[0]
    return account if re.fullmatch(r"[A-Za-z0-9_.-]{1,254}", account) else None


def _agent_events(log_path: Path) -> tuple[dict, dict]:
    """Read the last context and completion events from the mixed CLI stream."""
    events = {}
    try:
        with open_regular(log_path) as log:
            for raw in log:
                line = raw.decode("utf-8", "replace")
                if not line.lstrip().startswith("{"):
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                kind = event.get("type")
                if kind in ("review_context", "complete"):
                    events[kind] = event
    except OSError:
        pass
    return events.get("review_context", {}), events.get("complete", {})


def _review_scope(repo: Path, args: list[str]) -> tuple[dict, str | None]:
    requested = _type_options(args)
    for flag in ("--base", "--base-commit", "--dir"):
        value = _flag_value(args, flag)
        if value is not None:
            requested[flag[2:].replace("-", "_")] = value
    for flag in ("--include-untracked", "--agent"):
        if flag in args:
            requested[flag[2:].replace("-", "_")] = True
    selected_repo, problem = _review_directory(repo, args)
    if problem is None and selected_repo is not None:
        repo = selected_repo
    commit = requested.get("base_commit")
    branch = requested.get("base")
    if commit:
        return requested, _resolve_base_commit(repo, commit)
    if branch:
        return requested, _resolve_base_commit(repo, branch) or _resolve_base_commit(repo, f"origin/{branch}")
    return requested, None


def safe_replay_args(args: list[str]) -> list[str]:
    """Keep only scope options that the dashboard may replay from run history."""
    valued = {"--base", "--base-commit", "--dir", "--type", "-t"}
    flags = {"--uncommitted", "--committed", "--include-untracked", "--agent"}
    replay: list[str] = []
    index = 0
    while index < len(args):
        option = args[index]
        if option in flags:
            replay.append(option)
        elif (attached := _attached_type(option)) is not None:
            if "\0" not in attached:
                replay.extend([f"--type={attached}"] if attached.startswith("-") else ["-t", attached])
        elif (
            option in valued
            and index + 1 < len(args)
            and args[index + 1]
            and args[index + 1] not in flags
            and args[index + 1] not in valued
            and "\0" not in args[index + 1]
        ):
            value = args[index + 1]
            if option in {"--base", "--base-commit"} and value.startswith("-"):
                index += 1
                continue
            if value.startswith("-"):
                replay.append(f"--type={value}" if option == "-t" else f"{option}={value}")
            else:
                replay.extend((option, value))
            index += 1
        elif any(option.startswith(f"{flag}=") for flag in valued):
            flag, value = option.split("=", 1)
            if flag in {"--base", "--base-commit"} and value.startswith("-"):
                index += 1
                continue
            if value and "\0" not in value:
                if value.startswith("-"):
                    replay.append(f"--type={value}" if flag == "-t" else option)
                else:
                    replay.extend((flag, value))
        index += 1
    return replay


def replay_evidence(args: list[str]) -> list[str] | None:
    """Return dashboard-safe replay evidence, or omit it when it cannot fit API limits."""
    replay = safe_replay_args(args)
    return replay if len(replay) <= 32 else None


def _estimate_scope(args: list[str]) -> list[str] | None:
    """Compare equivalent flag spellings, but never merge scopes that dropped arguments."""
    canonical = replay_evidence(args)
    expanded = []
    for arg in args:
        option, separator, value = arg.partition("=")
        if separator and option in {"--base", "--base-commit", "--dir", "--type", "-t"} and not value.startswith("-"):
            expanded.extend((option, value))
        elif (attached := _attached_type(arg)) is not None:
            expanded.extend(("-t", attached))
        else:
            expanded.append(arg)
    return canonical if canonical == expanded else None


def _provider_evidence(context: dict, completion: dict) -> dict:
    evidence = {}
    for key, field in (("reviewType", "review_type"), ("baseBranch", "reported_base_branch")):
        value = context.get(key)
        if isinstance(value, str) and value:
            evidence[field] = value
    base_commit = context.get("baseCommit")
    if isinstance(base_commit, str) and re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", base_commit):
        evidence["reported_base_commit"] = base_commit
    for key, field in (("status", "completion_status"), ("outcome", "outcome")):
        value = completion.get(key)
        if isinstance(value, str):
            evidence[field] = value
    reused = completion.get("reused")
    if isinstance(reused, bool):
        evidence["reused"] = reused
    reviewed = completion.get("reviewedFiles")
    if isinstance(reviewed, list):
        evidence["reviewed_files"] = len(reviewed)
    unreviewed = completion.get("unreviewedFileCount")
    if type(unreviewed) is int:
        evidence["unreviewed_files"] = unreviewed
    for field in ("gate", "persistence"):
        detail = completion.get(field)
        if isinstance(detail, dict) and isinstance(detail.get("status"), str):
            evidence[f"{field}_status"] = detail["status"]
    return evidence


def _wait_seconds(text: str) -> int | None:
    """Seconds in CodeRabbit's wait text, such as '41 minutes' or '1 hour 5 minutes'."""
    parts = re.findall(r"(\d+)\s*(second|minute|hour|day)s?", text.lower())
    return sum(int(amount) * _WAIT_UNITS[unit] for amount, unit in parts) if parts else None


def rate_limit_details(log_path: Path) -> tuple[int | None, int | None]:
    """The wait and the plan's included reviews from CodeRabbit's rate-limit output, when present."""
    try:
        with open_regular(log_path) as log:
            text = log.read().decode("utf-8", "replace")
    except OSError:
        return None, None
    wait = None
    for line in text.splitlines():
        if not line.lstrip().startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        metadata = event.get("metadata") if isinstance(event, dict) else None
        if event.get("errorType") == "rate_limit" and isinstance(metadata, dict):
            wait = _wait_seconds(str(metadata.get("waitTime", "")))
    if wait is None:
        found = re.search(r"try again in ([^.\n\"]+)", text, re.IGNORECASE)
        wait = _wait_seconds(found.group(1)) if found else None
    included = re.search(r"used all (\d+) included reviews", text)
    return wait, int(included.group(1)) if included else None


def _agent_result(completion: dict, exit_code: int) -> str:
    unreviewed = completion.get("unreviewedFileCount")
    gate = completion.get("gate")
    gate_status = gate.get("status") if isinstance(gate, dict) else None
    if (
        completion.get("outcome") == "failed"
        or (isinstance(unreviewed, int) and unreviewed > 0)
        or gate_status == "incomplete"
    ):
        return "incomplete"
    if gate_status == "blocked":
        return "blocked"
    if exit_code:
        return "failure"
    if completion.get("status") == "review_skipped":
        return "skipped"
    if completion.get("reused") is True:
        return "reused"
    return "success" if completion.get("status") == "review_completed" else "incomplete"


WAIT_POLL_SECONDS = 15


class WaitCancelledError(Exception):
    """A queued review was cancelled before it started, from the dashboard or the command line."""


def _unconfirmed_stop_warning(docker_context: docker.DockerContext, request_id: str) -> str:
    """Explain how to stop a container after its runner exits."""
    args: list[str] = ["docker"]
    if isinstance(docker_context, docker.DockerTarget):
        args += ["--config", str(docker_context.config_dir), "--context", docker_context.context]
    elif docker_context:
        args += ["--context", str(docker_context)]
    args += ["stop", f"fluffle-{request_id}"]
    return (
        f"warning: Docker has not confirmed that {request_id} stopped. The container may still be running. "
        f"Stop it with: {_stop_command_text(args)}"
    )


def _poll_for_slot(cancellation: Event | None) -> None:
    if cancellation is None:
        time.sleep(WAIT_POLL_SECONDS)
    elif cancellation.wait(WAIT_POLL_SECONDS):
        raise WaitCancelledError()


def _wait_for_slot(
    state: State,
    profile: str,
    limit: int,
    request_id: str,
    repository: str,
    branch: str,
    cancellation: Event | None = None,
) -> None:
    """Block on the host until the profile has a free slot, marking the review as waiting meanwhile.

    The container still enforces the limit atomically when it starts, so this only decides
    when to launch. It is what lets the dashboard show a review that is queued.
    """
    announced = False
    started = utc_iso()
    try:
        while len(state.window_stamps(profile)) >= limit:
            state.mark_running(
                request_id,
                {
                    "profile": profile,
                    "repository": repository,
                    "branch": branch,
                    "started_at_utc": started,
                    "heartbeat_at_utc": utc_iso(),
                    "status": "waiting",
                    "pid": os.getpid(),
                },
            )
            if not announced:
                print(f"Profile '{profile}' is at its limit. Waiting for a free slot...", file=sys.stderr)
                announced = True
            if state.cancel_requested(request_id):
                raise WaitCancelledError()
            _poll_for_slot(cancellation)
        # A slot can open in the same moment a cancel arrives. Honour a cancel that is already there
        # before the container starts. The window after this check is small; the review is then visible
        # as running, and Stop still applies.
        if state.cancel_requested(request_id):
            raise WaitCancelledError()
    except BaseException:
        if announced:
            state.clear_running(request_id)
        raise


def stop_running(state: State, docker_context: docker.DockerContext, request_id: str) -> bool:
    """Record stop intent before Docker returns the interrupted process to its runner."""
    state.request_cancel(request_id)
    return docker.stop_container(docker_context, f"fluffle-{request_id}")


def local_agent_policy(state: State) -> policy.Policy:
    plan = policy.load(state)
    if not plan or "pr-agent" not in plan.images:
        raise ConfigError("Pin the local PR-Agent image in reviewers.toml before adding a PR-Agent attempt.")
    return replace(plan, images={"pr-agent": plan.images["pr-agent"]})


def run_pr_agent_attempt(
    state: State, run_id: str, request: dict, repo: Path, cancel: Event, context: docker.DockerContext
) -> int:
    """Run only the local diff reviewer. No account, provider credentials or quota are involved."""
    plan = local_agent_policy(state)
    started = utc_iso()
    stop = policy.StopSignal(state, run_id, cancel)
    info = {
        "provider": "pr-agent",
        "profile": "pr-agent:local",
        "repository": request["repository"],
        "branch": current_branch(repo),
        "started_at_utc": started,
        "status": "running",
        "pid": os.getpid(),
    }
    with state.transition():
        if stop.is_set():
            return EXIT_INTERRUPTED
        # The log comes first: for a running review without one, readers ask Docker for its container.
        log = state.running_log(run_id)
        log.write_text("PR-Agent is reviewing the saved diff locally.\n", encoding="utf-8")
        state.mark_running(run_id, info)
    try:
        base = request["head"] if request["local"] else request["base"]
        check = policy.CheckSet().run(
            plan,
            state,
            repo,
            stop,
            True,
            base,
            committed_head=None if request["local"] else request["head"],
            staged=request["local"],
            docker_host=docker.scanner_host(context),
        )["pr-agent"]
        status = check["status"]
        if stop.is_set() or status == "cancelled":
            result, completion, rc = "interrupted", "cancelled", EXIT_INTERRUPTED
        elif status in {"clean", "findings"}:
            result, completion, rc = "success", "review_completed", EXIT_OK
        elif status == "skipped":
            result, completion, rc = "skipped", "review_skipped", EXIT_OK
        else:
            result, completion, rc = "incomplete" if status == "partial" else "failure", status, EXIT_FAIL
        tokens = check.get("tokens")
        seconds = f" · {check['duration_seconds']:g}s" if "duration_seconds" in check else ""
        evidence = {
            "provider": "pr-agent",
            "profile": "local",
            "completion_status": completion,
            "review_input": {
                "kind": "frozen-diff",
                "base": base,
                "head": request["head"],
                "local": request["local"],
                "patch_sha256": check.get("patch_sha256"),
                "network": "none",
            },
            "runner_image_id": plan.images["pr-agent"],
            "checks": {"pr-agent": check},
            "reused": False,
            "usage_summary": f"PR-Agent (local) {status}{seconds} · tokens {'unknown' if tokens is None else tokens}",
        }
        with log.open("a", encoding="utf-8") as output:
            print(f"PR-Agent {completion} ({status}).", check.get("reason", ""), file=output)
            for finding in check.get("findings", []):
                print(f"{finding['path']}:{finding['line']}", file=output)
        state.write_evidence(run_id, evidence)
        state.append_run(
            {key: info[key] for key in ("profile", "repository", "branch", "started_at_utc")}
            | {
                "request_id": run_id,
                "finished_at_utc": utc_iso(),
                "output_path": "",
                "exit_code": str(rc),
                "result": result,
            }
        )
        return rc
    finally:
        state.clear_running(run_id)


def run_review(
    config: Config,
    state: State,
    *,
    review_args: list[str],
    dry_run: bool,
    api_key: str | None = None,
    **options: Any,
) -> int:
    """Run one review. A key reaches the runner only as a private, read-only file removed afterwards.

    ``--api-key`` in ``review_args`` is refused before anything starts; pass the key as ``api_key``.
    """
    reject_inline_api_key(review_args)
    if not dry_run:
        state.sweep_api_keys()
    if api_key is None or dry_run:
        key_file = docker.API_KEY_DRY_RUN_SOURCE if api_key is not None else None
        return _run_review(config, state, review_args=review_args, dry_run=dry_run, api_key_file=key_file, **options)
    with state.api_key_file(api_key) as key_file:
        return _run_review(config, state, review_args=review_args, dry_run=dry_run, api_key_file=key_file, **options)


def _starts_no_review(args: list[str]) -> bool:
    """CodeRabbit reads saved findings, usage, prompts or help with these arguments instead of reviewing a change."""
    return args[:1] == ["findings"] or not {"--usage", "--show-prompts", "--help", "-h"}.isdisjoint(args)


def _default_scope(config: Config, rel: str, args: list[str]) -> list[str]:
    """An explicit scope or base replaces the configured pair, even for a one-off profile."""
    if _starts_no_review(args):
        return args
    mapping = config.repos.get(rel)
    scope_options = {"--committed", "--uncommitted", "--type", "--base", "--base-commit"}
    # The short option can hold its value, as in -tcommitted.
    if not mapping or any(arg.startswith("-t") or arg.partition("=")[0] in scope_options for arg in args):
        return args
    return [
        *([f"--{mapping.scope}"] if mapping.scope else []),
        *(["--base", mapping.base] if mapping.base else []),
        *args,
    ]


def _run_review(
    config: Config,
    state: State,
    *,
    repo_arg: str,
    profile_override: str | None,
    wait: bool,
    dry_run: bool,
    max_files: int,
    review_args: list[str],
    docker_context: docker.DockerContext,
    source_dir: Path,
    image: str = docker.IMAGE_TAG,
    preflight: bool = False,
    request_id: str | None = None,
    cancellation: Event | None = None,
    selection: Selection | None = None,
    expected_head: str | None = None,
    recoverable_container: bool = False,
    on_create_started: Callable[[], None] | None = None,
    on_create_process: Callable[[int], None] | None = None,
    on_create_settled: Callable[[], None] | None = None,
    start_guard: Callable[[], AbstractContextManager[bool]] | None = None,
    worker_runtime: bool = False,
    check_set: policy.CheckSet | None = None,
    api_key_file: Path | None = None,
) -> int:
    if request_id is not None and not REQUEST_ID_RE.fullmatch(request_id):
        raise ConfigError("Invalid dashboard request ID. Start the review again from the dashboard.")
    review_args = strip_separator(review_args)
    # Frozen requests and dashboard replays already have a scope, including an intentionally empty one.
    sel = selection or select_repo(config, repo_arg, profile_override)
    if selection is None and request_id is None:
        review_args = _default_scope(config, sel.rel, review_args)
    original_review_args = list(review_args)
    automatic_local_base = _automatic_local_base(original_review_args)
    reject_state_inside_checkout(state, sel.repo)
    # Recorded before Git runs, and compared last before the launch: a link may take the folder's place at any time.
    selected_folder, _problem = _review_directory(sel.repo, review_args)
    # Even a dry run inspects HEAD and may print it while choosing a base.
    admission = admit_metadata(sel.repo, config.root)
    if not admission.usable:
        raise ConfigError(f"{metadata_problem(sel.rel, config.root)} No review was started, so no quota was used.")
    checkout = _selected_checkout(sel.repo, admission, review_args)
    if checkout is None:
        _selected, problem = _review_directory(sel.repo, review_args)
        problem = problem or (
            f"--dir {_flag_value(review_args, '--dir')} is in another Git repository inside '{sel.rel}', not in one "
            "of its submodules. Review that repository by its own path."
        )
        raise ConfigError(f"{problem} No review was started, so no quota was used.")
    # Resolve the mount once, here, so a metadata change while the review waits for a slot cannot drop it.
    admitted_mounts = _mounts_of(admission)

    review_args = pin_uncommitted_base(sel.repo, review_args)
    profile = config.profile(sel.profile)
    # CodeRabbit resolves the branch from HEAD. By default we still run the review: the attempt
    # is recorded like any other run, so a failure shows up in history and the dashboard.
    # --preflight turns this into a refusal that spends no quota.
    no_commits = _git(checkout, "rev-parse", "--verify", "--quiet", "HEAD") is None
    if no_commits:
        message = f"repository '{sel.rel}' has no commits, so CodeRabbit may fail to resolve HEAD."
        if preflight:
            raise ConfigError(f"{message} --preflight is set, so no review was started.")
        print(f"warning: {message} Running anyway; a failure is recorded.", file=sys.stderr)

    count = changed_file_count(sel.repo, review_args, checkout)
    if count is not None and count > max_files:
        print(
            f"warning: this scope has {count} files; CodeRabbit rejects reviews over "
            f"{max_files}. Narrow the scope with --base, --dir, or a single commit.",
            file=sys.stderr,
        )

    if dry_run:
        auth_home = state.auth_home(sel.profile)
        request_id = make_request_id()
        cmd = docker.review_command(
            context=docker_context,
            image=image,
            auth_home=auth_home,
            review_dir=state.review_dir(sel.profile),
            repo=sel.repo,
            profile=sel.profile,
            limit=profile.limit,
            advisory_limit=not wait,
            wait=False,
            request_id=request_id,
            name=f"fluffle-{request_id}",
            extra_mounts=admitted_mounts,
            mirror_checkout=bool(admitted_mounts and admission.submodules),
            expected_head=expected_head
            or (_flag_value(review_args, "--base-commit") if automatic_local_base else None),
            review_args=review_args,
            api_key_file=api_key_file,
            limits=config.runner_limits,
        )
        print(format_command(cmd))
        return EXIT_OK

    # A base that cannot resolve is a guaranteed failure inside CodeRabbit, and that failure
    # would still spend a slot. Refuse here, before the image build or any container exists.
    problem = base_problem(sel.repo, review_args)
    if problem is not None:
        raise ConfigError(f"{problem} No review was started, so no quota was used.")

    plan = policy.load(state)
    state.ensure_profile(sel.profile)
    request_id = request_id or make_request_id()

    def unchanged() -> bool:
        return (
            admit_metadata(sel.repo, config.root) == admission
            and _selected_checkout(sel.repo, admission, original_review_args) == checkout
            # A link in its place can lead to another folder of the same checkout.
            and _review_directory(sel.repo, original_review_args)[0] == selected_folder
        )

    def same_image() -> bool:
        """False when another build has moved the tag since this review's build. A worker launches by ID.

        Reviews launch by tag, because Docker may already have removed an earlier image. Asked before and after the
        run, this keeps a run that may have used either image out of the estimates.
        """
        return worker_runtime or docker.image_id(docker_context, image) == built_image

    changed = (
        f"'{sel.rel}' changed while this review was being prepared, so its Git metadata is no longer usable "
        "by the runner. Start the review again. No review was started, so no quota was used."
    )
    built_image = image if worker_runtime else docker.build_image(docker_context, image, source_dir)
    # After every long wait, check the metadata again before Git reads the checkout.
    if not worker_runtime and not unchanged():
        return _refuse_before_launch(state, request_id, cancellation, changed)
    estimate_group = None
    estimate = None
    scope = _estimate_scope(original_review_args)
    if not (isinstance(built_image, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", built_image)):
        built_image = None
    if count is not None and count > 0 and scope is not None and built_image:
        # Keep potentially private arguments out of the group identifier. File bands are 1, 2-3, 4-7, ...
        # Run records name a repository by its path below the root folder, so the root tells two of them apart.
        root = str(config.root)
        settings = (root, count.bit_length(), scope, built_image, config.runner_limits, plan, worker_runtime)
        estimate_group = hashlib.sha256(repr(settings).encode("utf-8", "surrogatepass")).hexdigest()
        if estimate := policy.estimate(state, sel.rel, sel.profile, estimate_group):
            print(estimate, file=sys.stderr)
    if automatic_local_base:
        review_args = pin_uncommitted_base(sel.repo, original_review_args)
        problem = base_problem(sel.repo, review_args)
        if problem is not None:
            raise ConfigError(f"{problem} No review was started, so no quota was used.")

    sidecar_path = state.review_account_path(sel.profile, request_id)
    branch = current_branch(sel.repo)
    # The host alone decides when to wait. The container starts with WAIT_FOR_SLOT=0, so it never waits
    # itself: a slot taken after the host's check is refused there, and the loop below waits again.
    aborts: list[bool] = []  # one entry per container stop requested after the container started

    def abort_container() -> bool:
        confirmed = docker.stop_container(docker_context, f"fluffle-{request_id}")
        aborts.append(confirmed)
        return confirmed

    while True:
        if wait:
            try:
                _wait_for_slot(state, sel.profile, profile.limit, request_id, sel.rel, branch, cancellation)
            except (KeyboardInterrupt, WaitCancelledError):
                state.clear_running(request_id)
                return EXIT_INTERRUPTED
            if not unchanged():
                return _refuse_before_launch(state, request_id, cancellation, changed)
            # The checkout may have moved while this review waited; record what the container will see.
            branch = current_branch(sel.repo)
            # Resolve an automatic local-only base after waiting so it follows the current HEAD.
            if automatic_local_base:
                review_args = pin_uncommitted_base(sel.repo, original_review_args)
            # The base may have been deleted while this review waited. Refuse before any container starts,
            # and drop the waiting entry so it does not show as queued.
            problem = base_problem(sel.repo, review_args)
            if problem is not None:
                return _refuse_before_launch(
                    state, request_id, cancellation, f"{problem} No review was started, so no quota was used."
                )
        # Only what is still true at launch may be passed to the runner.
        if not unchanged():
            return _refuse_before_launch(state, request_id, cancellation, changed)
        cmd = docker.review_command(
            context=docker_context,
            image=image,
            auth_home=state.auth_home(sel.profile),
            review_dir=state.review_dir(sel.profile),
            repo=sel.repo,
            profile=sel.profile,
            limit=profile.limit,
            advisory_limit=not wait,
            wait=False,
            request_id=request_id,
            name=f"fluffle-{request_id}",
            extra_mounts=admitted_mounts,
            mirror_checkout=bool(admitted_mounts and admission.submodules),
            expected_head=expected_head
            or (_flag_value(review_args, "--base-commit") if automatic_local_base else None),
            review_args=review_args,
            api_key_file=api_key_file,
            limits=config.runner_limits,
            **({"rootless": True} if worker_runtime else {}),
        )
        requested_scope, base_commit = _review_scope(sel.repo, review_args)
        started = utc_iso()
        prelaunch_wait = plan is not None and not recoverable_container
        live_info = {
            "profile": sel.profile,
            "repository": sel.rel,
            "branch": branch,
            "started_at_utc": started,
            "status": "waiting" if prelaunch_wait else "running",
            "pid": os.getpid(),
        }
        with state.transition():
            # A Stop accepted while the Git checks above ran is honoured here, before Docker is reached.
            if (cancellation is not None and cancellation.is_set()) or state.cancel_requested(request_id):
                state.clear_running(request_id)
                return EXIT_INTERRUPTED
            state.mark_running(request_id, live_info)
        account_path = sidecar_path
        try:
            account_path.unlink(missing_ok=True)
        except OSError:
            # A previous attempt may have left stale evidence. This review can still run.
            account_path = None
        clock_start = time.monotonic()
        rc = 1
        interrupted = False
        aborts.clear()
        recounted = False
        checks = {}
        stats = {}

        try:
            options = {"cancellation": cancellation} if cancellation is not None else {}
            if recoverable_container:
                options["recoverable_review"] = (docker_context, f"fluffle-{request_id}")
                if on_create_started is not None:
                    options["on_create_started"] = on_create_started
                if on_create_process is not None:
                    options["on_create_process"] = on_create_process
                if on_create_settled is not None:
                    options["on_create_settled"] = on_create_settled
                if start_guard is not None:
                    options["start_guard"] = start_guard
            if plan:
                stop = policy.StopSignal(state, request_id, cancellation)
                options["cancellation"] = stop
                scope = {}
                # The base was resolved in the checkout that --dir selects, so the checks read the same one.
                if requested_scope.get("committed") or requested_scope.get("type") == "committed":
                    scope["committed_head"] = _resolve_base_commit(checkout, "HEAD") or ""
                checks = (check_set if check_set is not None else policy.CheckSet()).run(
                    plan,
                    state,
                    checkout,
                    stop,
                    selection is not None or "--include-untracked" in review_args,
                    base_commit,
                    unchanged=unchanged,
                    docker_host=docker.scanner_host(docker_context) if plan.images else docker.DEFAULT_SCANNER_HOST,
                    **scope,
                )
            with plan.slot(state, stop) if plan else nullcontext(True) as ready:
                if ready and prelaunch_wait:
                    with state.transition():
                        ready = not stop.is_set()
                        if ready:
                            state.mark_running(request_id, {**live_info, "status": "running"})
                if ready:
                    # The checkout may have changed during image preparation, admission or a quota wait.
                    if estimate_group:
                        # Git reads the checkout only while its metadata is still the admitted one.
                        recount = (changed_file_count(sel.repo, review_args, checkout) or 0) if unchanged() else 0
                        stale = None
                        if recount.bit_length() != count.bit_length():
                            stale = "the change has another size now"
                        elif not same_image():
                            stale = "the runner image has changed"
                        if stale:
                            estimate_group = None
                            if estimate:
                                print(f"note: {stale}. Ignore the estimate above.", file=sys.stderr)
                        recounted = True
                    # Those waits and that count can outlast the original Git checks. This one comes last.
                    if not unchanged() or (
                        (plan or recounted) and (base_problem(sel.repo, review_args) or not unchanged())
                    ):
                        return _refuse_before_launch(
                            state,
                            request_id,
                            cancellation,
                            "The checkout or its base changed before launch. Retry. No quota was used.",
                        )
                    # A Stop pressed during those Git calls found no container to stop.
                    with state.transition():
                        ready = not state.cancel_requested(request_id)
                if ready:
                    with (
                        docker.measure_container(docker_context, f"fluffle-{request_id}")
                        if plan
                        else nullcontext({}) as stats
                    ):
                        rc = docker.run_container(
                            cmd, log_path=state.running_log(request_id), on_abort=abort_container, **options
                        )
                else:
                    rc = docker.CANCELLED_BEFORE_START
            active_cancellation = options.get("cancellation")
            if rc == docker.CANCELLED_BEFORE_START or (
                rc != 0 and active_cancellation is not None and active_cancellation.is_set() and aborts
            ):
                # A failure that finished before Stop arrived stays a failure.
                interrupted = True
                if aborts and not aborts[-1]:
                    print(_unconfirmed_stop_warning(docker_context, request_id), file=sys.stderr)
        except KeyboardInterrupt:
            interrupted = True
            rc = EXIT_INTERRUPTED
            if not (aborts[-1] if aborts else abort_container()):
                print(_unconfirmed_stop_warning(docker_context, request_id), file=sys.stderr)
        except OSError as exc:
            # The live log could not be opened or read. No container is left behind, but the
            # attempt still belongs in history, so fall through and record it as a failure.
            print(f"error: could not capture live output: {exc}", file=sys.stderr)
            if aborts and not aborts[-1]:
                print(_unconfirmed_stop_warning(docker_context, request_id), file=sys.stderr)
        except (docker.DockerError, TimeoutError):
            state.clear_running(request_id)
            raise
        if recoverable_container and aborts and not aborts[-1]:
            state.clear_running(request_id)
            raise docker.CleanupPendingError("Docker could not confirm container cleanup.")
        if rc == EXIT_QUOTA and wait and not interrupted:
            # The container refused: another review took the last slot after the host saw one free.
            # Nothing ran, so this attempt is not recorded. The live entry stays, back to "waiting", so
            # Stop and the dashboard log keep working during the pause; it is cleared only at the end.
            print("Another review took the last slot. Waiting again...", file=sys.stderr)
            with state.transition():
                state.mark_running(
                    request_id,
                    {
                        "profile": sel.profile,
                        "repository": sel.rel,
                        "branch": branch,
                        "started_at_utc": started,
                        "status": "waiting",
                        "pid": os.getpid(),
                    },
                )
            try:
                _poll_for_slot(cancellation)
            except (KeyboardInterrupt, WaitCancelledError):
                state.clear_running(request_id)
                return EXIT_INTERRUPTED
            continue
        if rc in {137, 143} and state.cancel_requested(request_id):
            interrupted = True
        duration = round(time.monotonic() - clock_start, 3)
        metadata = _runner_metadata(state.running_log(request_id))
        branch = metadata.pop("branch", branch)
        state.clear_running(request_id)
        break
    finished = utc_iso()

    output = state.review_dir(sel.profile) / f"{request_id}.txt"
    report_rel = output.relative_to(state.root).as_posix() if _is_regular(output) else ""
    agent = "--agent" in review_args and not _starts_no_review(review_args)
    context, completion = _agent_events(output if report_rel else state.retained_log(request_id)) if agent else ({}, {})
    if interrupted:
        result = "interrupted"
    elif rc == EXIT_RATE_LIMITED:
        result = "rate_limited"
        wait_for, included = rate_limit_details(output if report_rel else state.retained_log(request_id))
        reset_at = time.time() + wait_for if wait_for else None
        state.record_provider_limit(sel.profile, reset_at, included)
        when = f" It resets at {utc_iso(reset_at)}." if reset_at else ""
        print(
            f"CodeRabbit's own review limit is reached for {sel.profile}.{when} No Fluffle slot was used.",
            file=sys.stderr,
        )
    elif agent:
        result = _agent_result(completion, rc)
        persistence = completion.get("persistence")
        if isinstance(persistence, dict) and persistence.get("status") == "failed":
            print("warning: CodeRabbit could not save its local review state. See the review output.", file=sys.stderr)
    else:
        result = "failure" if rc else "success"

    replay_args = replay_evidence(original_review_args)
    evidence = {
        "provider": "coderabbit",
        "fluffle_version": __version__,
        "mode": "agent" if agent else "text",
        "requested_scope": requested_scope,
        "duration_seconds": duration,
        **metadata,
        **_provider_evidence(context, completion),
    }
    if expected_head:
        evidence["review_input"] = {"kind": "checkout", "head": expected_head, "base": base_commit}
    if (
        result == "success"
        and estimate_group
        and all(row["status"] in {"clean", "findings", "skipped"} and not row.get("reused") for row in checks.values())
        and same_image()
    ):
        evidence["estimate_group"] = estimate_group
    if replay_args is not None:
        evidence["replay_args"] = replay_args
    account = _review_account(account_path) if account_path is not None else None
    if account is not None:
        evidence["reviewer_identity"] = {"account": account, "source": "coderabbit auth status"}
    if worker_runtime:
        evidence["runner_image_id"] = image
    if base_commit is not None:
        evidence["requested_base_commit"] = base_commit
    evidence.update(policy.metrics(stats, completion, duration, checks))
    print(evidence["usage_summary"], file=sys.stderr)
    state.write_evidence(request_id, evidence)

    state.append_run(
        {
            "request_id": request_id,
            "started_at_utc": started,
            "finished_at_utc": finished,
            "profile": sel.profile,
            "repository": sel.rel,
            "branch": branch,
            "output_path": report_rel,
            "exit_code": str(rc),
            "result": result,
        }
    )
    if report_rel:
        print(f"Saved review: {output}")
    command_exit = EXIT_INTERRUPTED if interrupted else rc or int(result in {"incomplete", "blocked"})
    print(f"Review {result} (exit {command_exit}). Request id: {request_id}")
    return command_exit

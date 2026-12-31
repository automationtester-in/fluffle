"""Onboard a repository: read the GitHub account from gh, match the repo's owner, and map it to a profile.

The rule is simple. If the repository's GitHub owner is the account gh is signed in as, or an
organization that account belongs to, the repository can be onboarded to a profile named after
that owner without any more questions. Anything else needs an explicit --profile.

Only the settings file (config.toml) is changed. CodeRabbit sign-in stays a separate, browser-based step: the
runner cannot tell which CodeRabbit account a browser signs in with, so it asks you to confirm.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from fluffle.config import (
    BACKUP_DIR_NAME,
    PROFILE_NAME,
    RESERVED_PROFILE_NAMES,
    Config,
    ConfigError,
    _shell_quote,
    contained_path,
    legacy_document,
    load_document,
    parse_config,
    render_settings,
    resolve_path,
    safe_repository_key,
    same_entry,
    same_name,
    settings_command,
)
from fluffle.gitenv import git_checkout_environment
from fluffle.state import file_lock, restrict

GH_TIMEOUT_SECONDS = 20
MISSING_SETTINGS = "The settings file is missing. Restore it or restart the dashboard before changing setup."
# scp-like (git@host:owner/name), ssh:// and https:// remotes. The host may be an SSH alias from ~/.ssh/config.
_REMOTE = re.compile(
    r"^(?:(?:ssh://)?(?:[^@/\s]+@)?(?P<host1>[A-Za-z0-9_.-]+)[:/]"
    r"|https?://(?:[^@/\s]+@)?(?P<host2>[A-Za-z0-9_.-]+)/)"
    r"(?P<owner>[A-Za-z0-9_.-]+)/(?P<name>[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)

# Any remote on another host. The path may have more parts than owner/name, because GitLab groups can be nested.
# One letter before the colon is a host only after a user name; alone it is a Windows drive.
_HOSTED_REMOTE = re.compile(
    r"^(?:(?P<scheme>ssh|git|https?)://(?:[^@/\s]*@)?(?P<host1>[A-Za-z0-9_.-]+)(?::\d+)?/"
    r"|(?:[^@/:\s]+@)?(?P<host2>(?<=@)[A-Za-z0-9_.-]+|[A-Za-z0-9_.-]{2,}):(?!//|:))"
    r"/?(?P<path>[^\s?#]+)$"
)
# Onboarding only ever matches github.com remotes, so every identity query is scoped to that host.
GITHUB_HOST = "github.com"
# Hosts whose first path part is the owner: a GitLab user or group, or a Bitbucket workspace.
_OWNER_HOSTS = {"gitlab.com": "GitLab", "bitbucket.org": "Bitbucket"}
# The same services over port 443, for networks that block SSH's own port.
_SSH_443_HOSTS = {
    "ssh.github.com": GITHUB_HOST,
    "altssh.gitlab.com": "gitlab.com",
    "altssh.bitbucket.org": "bitbucket.org",
}


class GhError(RuntimeError):
    """gh is missing, not signed in, or did not answer."""


def _rename_no_replace(source: Path, destination: Path) -> None:
    """Atomically publish a staged file without replacing an existing destination."""
    if os.name == "nt":  # pragma: no cover - Windows-only os.rename refuses an existing destination
        os.rename(source, destination)
        return
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    try:
        if sys.platform == "darwin":
            rename_exclusive = libc.renamex_np
            rename_exclusive.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
            result = rename_exclusive(os.fsencode(source), os.fsencode(destination), 0x00000004)
        else:
            rename_exclusive = libc.renameat2
            rename_exclusive.argtypes = (
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            )
            result = rename_exclusive(-100, os.fsencode(source), -100, os.fsencode(destination), 1)
    except AttributeError as exc:
        raise OSError("This filesystem does not support atomic no-replace publication.") from exc
    if result != 0:
        error_code = ctypes.get_errno()
        raise OSError(error_code, os.strerror(error_code), destination)


@dataclass(frozen=True)
class GhIdentity:
    login: str  # the active gh account
    orgs: frozenset[str] = frozenset()  # organizations the active account belongs to
    accounts: frozenset[str] = frozenset()  # every GitHub account gh is signed in to, including login


_ACCOUNT_LINE = re.compile(r"Logged in to \S+ (?:account|as) (\S+)")


_NOT_SIGNED_IN = "gh is not signed in. Run 'gh auth login' to link your GitHub account."


def _gh(args: list[str], *, merge_stderr: bool = False, failed: str = _NOT_SIGNED_IN) -> str:
    if shutil.which("gh") is None:
        raise GhError("GitHub CLI (gh) is not installed. Install it from https://cli.github.com.")
    try:
        proc = subprocess.run(
            ["gh", *args],
            capture_output=True,
            encoding="utf-8",  # gh writes it on every system; Windows would assume another
            errors="replace",
            check=False,
            timeout=GH_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise GhError("gh did not answer in time.") from None
    text = proc.stdout + (proc.stderr if merge_stderr else "")
    if proc.returncode != 0 and not merge_stderr:
        raise GhError(failed)
    return text


def gh_identity() -> GhIdentity:
    """The active gh account, every account gh is signed in to, and the active account's organizations."""
    login = _gh(["api", "--hostname", GITHUB_HOST, "user", "--jq", ".login"]).strip()
    if not login:
        raise GhError("gh returned no account name.")
    try:
        orgs = _gh(["api", "--hostname", GITHUB_HOST, "user/orgs", "--paginate", "--jq", ".[].login"])
    except GhError:
        # A token can read the verified login but lack the scope to list organizations. Keep the login and
        # infer no organization membership.
        orgs = ""
    # 'gh auth status' prints to stderr and lists every signed-in account on this host.
    status = _gh(["auth", "status", "--hostname", GITHUB_HOST], merge_stderr=True)
    accounts = frozenset(_ACCOUNT_LINE.findall(status)) | {login}
    return GhIdentity(
        login=login,
        orgs=frozenset(line.strip() for line in orgs.splitlines() if line.strip()),
        accounts=accounts,
    )


def resolve_ssh_host(host: str) -> str:
    """The real host name behind an SSH alias, using 'ssh -G' (reads ~/.ssh/config, connects to nothing)."""
    if host.lower() == "github.com":
        return host
    if shutil.which("ssh") is None:
        return host
    try:
        proc = subprocess.run(
            ["ssh", "-G", host], capture_output=True, text=True, check=False, timeout=GH_TIMEOUT_SECONDS
        )
    except (OSError, subprocess.TimeoutExpired):
        return host
    for line in proc.stdout.splitlines():
        if line.startswith("hostname "):
            return line.split(None, 1)[1].strip()
    return host


def parse_github_remote(url: str, resolve_host=resolve_ssh_host) -> tuple[str, str] | None:
    """(owner, name) if the remote points at GitHub, directly or through an SSH alias; otherwise None."""
    match = _REMOTE.match(url.strip())
    if match is None:
        return None
    # An https:// URL names its host literally; git does not read SSH aliases for HTTPS. Only the SSH forms
    # are resolved through ~/.ssh/config.
    if match.group("host2") is not None:
        host = match.group("host2")
    else:
        host = resolve_host(match.group("host1"))
    if host.lower() != "github.com":
        return None
    return match.group("owner"), match.group("name")


class OtherOrigin(NamedTuple):
    """An 'origin' remote that is not on GitHub: a sentence part saying where it is, and its owner when known."""

    place: str
    owner: str | None


def parse_other_remote(url: str, resolve_host=resolve_ssh_host) -> OtherOrigin | None:
    """Where a remote that is not on GitHub points, without any sign-in the URL holds. None for GitHub or a path."""
    match = _HOSTED_REMOTE.match(url.strip())
    if match is None or "@" in match.group("path"):
        return None  # an @ this late means a mistyped URL, where a part of a sign-in can stand in the host's place
    # As in parse_github_remote, only the SSH forms can name an alias.
    literal = match.group("scheme") not in (None, "ssh")
    named = match.group("host1") or match.group("host2")
    host = (named if literal else resolve_host(named)).lower()
    host = _SSH_443_HOSTS.get(host, host)
    if host == GITHUB_HOST:
        return None
    service = _OWNER_HOSTS.get(host)
    owner, _, name = match.group("path").partition("/")
    # A mistyped URL can hold anything here, so only a plain name is repeated.
    if service is None or not name or not re.fullmatch(r"[A-Za-z0-9_.-]+", owner):
        return OtherOrigin(f"on {service or host}", None)
    return OtherOrigin(f"on {service}, owned by '{owner}'", owner)


def origin_slug(repo: Path) -> tuple[str, str] | None:
    """(owner, name) of the repository's 'origin' remote on GitHub, if it has one."""
    url = _origin_url(repo)
    return None if url is None else parse_github_remote(url)


def other_origin(repo: Path) -> OtherOrigin | None:
    """Where the repository's 'origin' remote is when it is on another host than GitHub."""
    url = _origin_url(repo)
    return None if url is None else parse_other_remote(url)


def _origin_url(repo: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            check=False,
            timeout=GH_TIMEOUT_SECONDS,
            env=git_checkout_environment(),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


_IDENTITY_CACHE: dict[str, object] = {"at": 0.0, "value": None}
IDENTITY_TTL_SECONDS = 600


def repository_path(value: str) -> Path:
    """Parse home-relative paths without rewriting explicitly relative components."""
    if value.startswith(("./", ".\\")):
        return Path(value)
    return Path(value).expanduser()


def cached_identity() -> GhIdentity:
    """gh_identity(), remembered for ten minutes so a page can ask on every keystroke."""
    now = time.time()
    if _IDENTITY_CACHE["value"] is None or now - float(_IDENTITY_CACHE["at"]) > IDENTITY_TTL_SECONDS:
        _IDENTITY_CACHE["value"] = gh_identity()
        _IDENTITY_CACHE["at"] = now
    return _IDENTITY_CACHE["value"]  # type: ignore[return-value]


def locate_repo(root: Path, arg: str, cwd: Path | None = None) -> Path:
    """Where a repository argument points, unchecked: absolute as-is, else from cwd (if given and a folder), else root.

    Every command that takes a repository path uses this lookup, so a root-relative path means the same everywhere.
    """
    try:
        raw = repository_path(arg)
    except RuntimeError as exc:
        raise ConfigError(f"cannot resolve {arg}: {exc}") from None
    if raw.is_absolute():
        return raw
    if cwd is not None and (cwd / raw).is_dir():
        return cwd / raw
    return root / raw


def mapped_key(config: Config, rel: str) -> str:
    """The key this repository is already mapped under, else rel. On a disk that ignores case, both spell one folder."""
    if rel not in config.repos:
        for key in config.repos:
            # Compare names, not targets: a link and the folder it leads to are two entries, even if only case differs.
            if same_name(key, rel) and same_entry(config.root / key, config.root / rel, config.root):
                return key
    return rel


def repository_key(config: Config, checkout: Path) -> str:
    """The key of a checkout inside root: the one it is mapped under, else its path under root as on disk."""
    return mapped_key(config, checkout.relative_to(config.root).as_posix())


def has_git_marker(folder: Path) -> bool:
    """True when folder has the .git directory or file that a review needs. A special file does not count."""
    marker = folder / ".git"
    return marker.is_dir() or marker.is_file()


def resolve_repo(root: Path, arg: str, cwd: Path | None = None, *, config_file: Path) -> Path:
    """A repository folder inside root. A relative path is taken from cwd first (if given), then from root.

    ``config_file`` is the settings file that names root; the advice for a repository outside root keeps it selected.
    """
    located = locate_repo(root, arg, cwd)
    candidate = contained_path(root, located)
    if candidate is None:
        raise ConfigError(
            f"{located} leads outside the root folder {root}. "
            f"Run `{settings_command(config_file, 'root set FOLDER')}` with a folder that contains it."
        )
    if not candidate.is_dir():
        raise ConfigError(f"not a folder: {candidate}")
    if not has_git_marker(candidate):
        raise ConfigError(f"not a Git repository: {candidate}")
    return candidate


def owner_relation(owner: str, identity: GhIdentity) -> str | None:
    """How the owner relates to the signed-in account, or None if it is unrelated."""
    lowered = owner.lower()
    if lowered == identity.login.lower():
        return "your GitHub account"
    if lowered in {org.lower() for org in identity.orgs}:
        return "an organization you belong to"
    if lowered in {account.lower() for account in identity.accounts}:
        return "another GitHub account you are signed in to with gh"
    return None


def _write_atomic(
    path: Path,
    text: str,
    *,
    expected_current: str | None = None,
    require_absent: bool = False,
    publication: list[str] | None = None,
    before_publish: Callable[[], None] | None = None,
) -> None:
    """Stage a file in its folder, then replace or atomically create its destination.

    ``expected_current`` detects changes observed before replacement on a best-effort basis.
    Manual editors do not share our lock, so a write between that check and ``os.replace`` can
    still be overwritten.
    """
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    published = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        if os.name == "posix":
            os.chmod(tmp, 0o600)
        if before_publish is not None:
            before_publish()
        if expected_current is not None and _read_config_text(path) != expected_current:
            raise ConfigError("The configuration changed. Check the repository again before saving.")
        if require_absent:
            try:
                _publish_new(tmp, path)
                published = True
            except FileExistsError:
                raise ConfigError(
                    "The configuration was created while saving. Read it again before making changes."
                ) from None
            except OSError as exc:
                raise ConfigError(
                    f"cannot create {path} without a risk of replacing another file ({exc}). "
                    "Keep the settings on another disk with --config or FLUFFLE_CONFIG."
                ) from None
        else:
            if publication is not None:
                publication[0] = "uncertain"
            os.replace(tmp, path)
            published = True
            if publication is not None:
                publication[0] = "published"
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            try:
                state = "were published" if published else "were not published"
                print(f"warning: settings {state}, but temporary-file cleanup failed: {exc}", file=sys.stderr)
            except (OSError, ValueError):
                pass


def _publish_new(staged: Path, path: Path) -> None:
    """Give a finished file its name. Raises FileExistsError instead of replacing anything."""
    try:
        os.link(staged, path)
    except FileExistsError:
        raise
    except OSError:  # no hard links on this filesystem
        _rename_no_replace(staged, path)


def _publish_backup(staged: Path, path: Path) -> None:
    """Name a finished backup, also on a filesystem that can neither link nor rename without replacing.

    Only Fluffle makes these timestamped names, and callers hold the settings lock, so a check is enough here.
    A new settings file gets no such fallback: another program could create it, and it must not be replaced.
    """
    try:
        _publish_new(staged, path)
    except FileExistsError:
        raise
    except OSError:
        if os.path.lexists(path):
            raise FileExistsError(path) from None
        os.replace(staged, path)


def _write_backup(config_file: Path, original: str) -> Path:
    """Keep a copy of the settings as they were before this save, under a new timestamped name.

    Backups are never replaced or deleted by Fluffle, so every earlier version stays available.
    """
    folder = config_file.parent / BACKUP_DIR_NAME
    try:
        folder.mkdir(mode=0o700)
    except FileExistsError:
        if not folder.is_dir():
            raise ConfigError(f"{folder} is not a folder. Move it away so Fluffle can keep settings backups.") from None
        # It may hold other things next to a custom settings file, so its permissions are left alone.
    else:
        if os.name == "posix":
            restrict(folder, 0o700)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    stem, suffix = config_file.stem, config_file.suffix
    # The copy gets its timestamped name only when it is complete, so a name in this folder always
    # stands for a whole earlier version, even if the process is killed while writing. mkstemp makes it 0600.
    fd, staged_name = tempfile.mkstemp(dir=folder, prefix=".", suffix=".tmp")
    staged = Path(staged_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(original)
        for attempt in range(1, 1000):
            backup = folder / (f"{stem}.{stamp}{suffix}" if attempt == 1 else f"{stem}.{stamp}-{attempt}{suffix}")
            try:
                _publish_backup(staged, backup)
            except FileExistsError:
                continue
            return backup
    finally:
        with contextlib.suppress(OSError):
            staged.unlink()
    raise ConfigError(f"Too many settings backups were made this second in {folder}. Try again.")


def _write_config(
    config_file: Path, original: str, updated: str, *, before_publish: Callable[[], None] | None = None
) -> tuple[Config, Path]:
    """Back up and write a config, detecting some concurrent edits on a best-effort basis.

    The lock used by callers coordinates Fluffle writers only. Manual editors do not participate,
    so an edit that lands after the final content check can be overwritten by atomic replacement.
    Returns the new settings and the backup of the previous ones.
    """
    if _read_config_text(config_file) != original:
        raise ConfigError("The configuration changed. Check the repository again before saving.")
    parsed_update = parse_config(config_file, text=updated)
    backup = _write_backup(config_file, original)
    publication = ["not-published"]
    try:
        _write_atomic(
            config_file,
            updated,
            expected_current=original,
            publication=publication,
            before_publish=before_publish,
        )
    except BaseException:
        if publication[0] == "not-published" or (publication[0] == "uncertain" and _unchanged(config_file, original)):
            # Nothing changed, so this backup would only repeat the current settings.
            try:
                backup.unlink()
            except OSError:
                pass
        raise
    return parsed_update, backup


def _unchanged(config_file: Path, original: str) -> bool:
    """True only when the settings provably still hold the original text."""
    try:
        return _read_config_text(config_file) == original
    except (OSError, ConfigError):
        return False


def _read_config_text(config_file: Path) -> str:
    try:
        with config_file.open(encoding="utf-8", newline="") as handle:
            return handle.read()
    except UnicodeDecodeError as exc:
        raise ConfigError(f"the settings file is not valid UTF-8: {exc}") from None


def _validate_config_source(expected_target: Path, expected_source: Path) -> None:
    try:
        source_target = resolve_path(Path(expected_source))
    except (OSError, RuntimeError):
        source_target = None
    if source_target != Path(expected_target):
        raise ConfigError("The settings file changed while saving. Refresh the dashboard and try again.")


def _check_checkout(config: Config, repo: str, expected_path: Path | None, expected_repository: str | None) -> Path:
    """Resolve a submitted repository and refuse it if it no longer matches the checked checkout and key."""
    checkout = resolve_repo(config.root, repo, config_file=config.config_file)
    if expected_path is not None and not is_checkout(checkout, expected_path):
        raise ConfigError("The checkout changed. Check the repository again before saving its mapping.")
    if expected_repository is not None and repository_key(config, checkout) != expected_repository:
        raise ConfigError("The repository key changed. Check the repository again before saving its mapping.")
    return checkout


def _validate_profile(profile: str) -> None:
    """Check a profile name before it is created or mapped; the same rule applies on load."""
    if profile.startswith("-"):
        raise ConfigError("profile names cannot start with '-'")
    if not PROFILE_NAME.fullmatch(profile):
        raise ConfigError(
            f"invalid profile name '{profile}': start with a letter, digit or '_', "
            "then use letters, digits, '-' and '_'"
        )
    if profile.casefold() in RESERVED_PROFILE_NAMES:
        raise ConfigError(
            f"profile name '{profile}' is reserved for Fluffle state; choose another name. "
            "For an existing profile, follow the README migration instructions. "
            "Leave indexed reports and evidence in place."
        )


def _document(config_file: Path) -> tuple[str, dict, Config]:
    """The current settings text, its document, and the validated settings."""
    original = _read_config_text(config_file)
    config = parse_config(config_file, text=original)
    return original, load_document(original, config_file), config


def check_limit(limit: object) -> None:
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ConfigError("reviews-per-hour must be a positive integer")


def add_profile(
    config_file: Path,
    profile: str,
    limit: int,
    *,
    expected_source: Path | None = None,
    expected_target: Path | None = None,
    validate_config: Callable[[Config], None] | None = None,
) -> Config:
    """Add a profile without adding a repository mapping.

    ``validate_config`` receives a fresh parse of the file at publish time, so a caller can refuse
    a save if the file changed after its own check.
    """
    _validate_profile(profile)
    check_limit(limit)
    with file_lock(config_file.with_name(config_file.name + ".lock")):
        original, doc, config = _document(config_file)
        if profile in config.profiles:
            raise ConfigError(f"profile '{profile}' already exists")
        _refuse_case_twin(config, profile)
        doc.setdefault("profiles", {})[profile] = {"reviews-per-hour": limit, "repos": []}

        def validate_source() -> None:
            if expected_source is not None:
                _validate_config_source(expected_target or config_file, expected_source)

        def validate_publish() -> None:
            validate_source()
            if validate_config is not None:
                validate_config(parse_config(config_file))

        validate_source()
        return _write_config(config_file, original, render_settings(doc), before_publish=validate_publish)[0]


def set_limit(config_file: Path, profile: str, limit: int) -> tuple[Config, int]:
    """Change the hourly target of an existing profile. Setting the same target again changes nothing.

    Returns the settings and the target read under the lock, so a caller reports what this change replaced.
    """
    check_limit(limit)
    with file_lock(config_file.with_name(config_file.name + ".lock")):
        original, doc, config = _document(config_file)
        previous = config.profile(profile).limit
        if previous == limit:
            return config, previous
        doc["profiles"][profile]["reviews-per-hour"] = limit
        return _write_config(config_file, original, render_settings(doc))[0], previous


def names_checkout(root: Path, rel: str, checkout: Path) -> bool:
    """True when a repository key spells this resolved checkout itself, in any case the disk accepts, and not a link."""
    # Compare names as on disk, because Windows resolves to those and macOS keeps the ones in the settings.
    located = root / rel
    return located.is_relative_to(root) and same_entry(checkout, located, root)


def is_checkout(checkout: Path, expected: str | Path) -> bool:
    """True when a resolved checkout or root is still the absolute path that was shown before."""
    # As text, because Windows paths ignore case even in a folder that is case-sensitive.
    return Path(expected).is_absolute() and str(checkout) == str(Path(expected))


def _resolves(root: Path, rel: str) -> bool:
    """True when a mapped repository is a Git checkout at exactly this place under root, as a review looks it up."""
    try:
        resolve_path(root / rel)  # raises on a symlink loop
        checkout = contained_path(root, root / rel)
        return checkout is not None and names_checkout(root, rel, checkout) and has_git_marker(checkout)
    except (OSError, RuntimeError):
        return False


def _is_real_folder(folder: Path) -> bool:
    """True when a resolved path is still a folder and not a symlink to another one."""
    try:
        return str(resolve_path(folder)) == str(folder) and folder.is_dir()
    except (OSError, RuntimeError):
        return False


def _same_root(saved: object, config_file: Path, root: Path) -> bool:
    """True when the saved root setting, which may be relative or use ~, already leads to this resolved folder."""
    if not isinstance(saved, str) or not saved:
        return False  # Loading refuses a missing or empty root, so it needs saving even from inside this folder.
    try:
        located = config_file.parent / Path(saved).expanduser()
        # A rename that changes only the case is a change. Compare text, because Windows paths ignore case, and
        # compare the setting as written, because Windows resolves it to the new case.
        written = os.path.abspath(located)
        if written != str(root) and written.casefold() == str(root).casefold():
            return False
        return str(resolve_path(located)) == str(root)
    except (OSError, RuntimeError, ValueError):
        return False  # An unusable root is a reason to set another one.


def set_root(config_file: Path, root: Path) -> Config | None:
    """Point the settings at another root folder, given as a resolved path. Mappings keep their relative paths.

    Returns None when the settings already name this folder.

    The current root may be gone already, because a moved folder is a common reason to run this, so the
    current settings are not resolved. Refuses when a mapped repository is not under the new root.
    """
    with file_lock(config_file.with_name(config_file.name + ".lock")):
        original = _read_config_text(config_file)
        doc = load_document(original, config_file)
        unchanged = _same_root(doc.get("root"), config_file, root)
        doc["root"] = str(root)
        updated = render_settings(doc)
        config = parse_config(config_file, text=updated)
        if unchanged:
            return None

        def check_repositories() -> None:
            # The settings resolve the folder again, so a link put in its place would lead to another root.
            if str(config.root) != str(root) or not _is_real_folder(root):
                raise ConfigError(f"the folder {root} changed. Nothing changed. Run this again.")
            missing = sorted(rel for rel in config.repos if not _resolves(config.root, rel))
            if missing:
                raise ConfigError(
                    f"these mapped repositories are not Git checkouts under {config.root}: {', '.join(missing)}. "
                    "Nothing changed. Move them there first, or remove each mapping with "
                    f"`{settings_command(config_file, 'unmap REPO')}`. If the current root no longer exists, "
                    f"take them out of repos in {config_file}, with any defaults tables for them, instead."
                )

        check_repositories()
        # Again just before the settings are replaced, because a folder can change while they are staged.
        return _write_config(config_file, original, updated, before_publish=check_repositories)[0]


def _refuse_changed_root(config: Config, expected_root: Path | None) -> None:
    """Under another root the same relative path is a different checkout than the person was shown."""
    # As text, because Windows paths ignore case even in a folder that is case-sensitive.
    if expected_root is not None and str(config.root) != str(expected_root):
        raise ConfigError(f"the root folder changed to {config.root}. Nothing changed. Run this again.")


def _root_check(config: Config) -> Callable[[], None]:
    """A check for just before a save: root can be a symlink that was pointed elsewhere since it was read."""
    return lambda: _refuse_changed_root(parse_config(config.config_file), config.root)


def _refuse_case_twin(config: Config, profile: str) -> None:
    """Name the new profile first; the rendered file is sorted, so its own check could name them the other way."""
    for existing in config.profiles:
        if existing.casefold() == profile.casefold():
            raise ConfigError(
                f"profile '{profile}' differs from '{existing}' only by case. Choose another name for the new profile."
            )


def _check_representable(rel: str) -> None:
    """Refuse a repository key that would not read back from the settings file as the same key."""
    try:
        normalized = safe_repository_key(rel)
    except ConfigError:
        raise ConfigError("This repository path cannot be stored in the settings file.") from None
    if normalized != rel or rel.strip() != rel or rel.splitlines() != [rel]:
        raise ConfigError("This repository path cannot be stored in the settings file.")


def _unmap(doc: dict, rel: str) -> None:
    """Take one repository out of every profile in a settings document."""
    for table in doc.get("profiles", {}).values():
        table["repos"] = [repo for repo in table.get("repos", []) if safe_repository_key(repo) != rel]


def _map(doc: dict, rel: str, profile: str) -> None:
    """Move one repository to a profile in a settings document."""
    _unmap(doc, rel)
    doc["profiles"][profile].setdefault("repos", []).append(rel)


def remove_mapping(config_file: Path, rel: str, *, expected_root: Path | None = None) -> tuple[Config, str]:
    """Remove one repository mapping. The checkout, its reports and its profile stay.

    Returns the settings and the profile the repository had when read under the lock. ``expected_root`` is the
    root folder that ``rel`` was worked out from.
    """
    with file_lock(config_file.with_name(config_file.name + ".lock")):
        original, doc, config = _document(config_file)
        _refuse_changed_root(config, expected_root)
        if rel not in config.repos:
            raise ConfigError(f"'{rel}' is not mapped to a profile. Nothing changed.")
        previous = config.repos[rel].profile
        _unmap(doc, rel)
        doc.get("defaults", {}).pop(rel, None)
        updated = render_settings(doc)
        return _write_config(config_file, original, updated, before_publish=_root_check(config))[0], previous


def set_mapping(
    config_file: Path,
    repo: str,
    profile: str,
    previous: str | None,
    *,
    expected_checkout: str | None = None,
    expected_repository: str | None = None,
    expected_source: Path | None = None,
    expected_target: Path | None = None,
    validate_config: Callable[[Config], None] | None = None,
) -> Config:
    """Set one repository mapping after checking the page's previous value."""
    _validate_profile(profile)
    if repo.splitlines() != [repo] or "\0" in repo:
        raise ConfigError("Enter a repository path without line breaks.")
    with file_lock(config_file.with_name(config_file.name + ".lock")):
        if expected_source is not None:
            _validate_config_source(expected_target or config_file, expected_source)

        def validate_source() -> None:
            if expected_source is not None:
                _validate_config_source(expected_target or config_file, expected_source)

        original, doc, config = _document(config_file)
        config.profile(profile)
        expected_path = Path(expected_checkout) if expected_checkout is not None else None
        checkout = _check_checkout(config, repo, expected_path, expected_repository)

        def validate_publish() -> None:
            # Config keeps only the resolved root, so re-resolve the root setting. Otherwise a root symlink
            # repointed during staging would pass the checkout check against the old root.
            current_settings = parse_config(config_file)
            if not is_checkout(current_settings.root, config.root):
                raise ConfigError("The configured root changed. Check the repository again before saving its mapping.")
            validate_source()
            if validate_config is not None:
                validate_config(current_settings)
            _check_checkout(config, repo, expected_path, expected_repository)

        rel = repository_key(config, checkout)
        if rel == ".":
            raise ConfigError("This repository is the configured root and cannot be mapped.")
        _check_representable(rel)
        current = config.repos.get(rel)
        current_profile = current.profile if current else None
        if current_profile != previous:
            raise ConfigError("The mapping changed. Check the repository again before saving.")
        if current_profile == profile:
            validate_source()
            return config
        _map(doc, rel, profile)
        return _write_config(config_file, original, render_settings(doc), before_publish=validate_publish)[0]


def _new_settings_text(root: Path) -> str:
    return render_settings({"root": str(root)})


def create_config(config_file: Path, root: Path, *, private_parent: bool = False) -> None:
    """Write a new settings file with a root folder and no profiles yet. Refuses to overwrite."""
    config_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if private_parent and os.name == "posix":
        restrict(config_file.parent, 0o700)
    # The same lock as add_mapping(), held from the existence check through the write. Otherwise a
    # concurrent 'fluffle add' could add a mapping after this check and be replaced by this write.
    with file_lock(config_file.with_name(config_file.name + ".lock")):
        if config_file.exists():
            raise ConfigError(f"{config_file} already exists")
        text = _new_settings_text(root)
        parse_config(config_file, text=text)
        _write_atomic(config_file, text, require_absent=True)


def ensure_config_root(config_file: Path, root: Path, *, create: bool | None = None) -> Config:
    """Create first-run settings or accept the existing settings only when its root matches.

    create=True only creates the file and fails if it already exists. create=False only accepts
    an existing file and fails if it is missing. None creates a missing file and accepts an existing one.
    """
    config_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with file_lock(config_file.with_name(config_file.name + ".lock")):
        if config_file.exists():
            if create:
                raise ConfigError("The settings file already exists. Reload the dashboard before choosing a root.")
            config = parse_config(config_file)
            if not is_checkout(config.root.resolve(), root.resolve()):
                raise ConfigError(f"The repository root is already configured as {config.root}.")
            return config
        if create is False:
            raise ConfigError(
                "The settings file is missing. Restore it or restart the dashboard before changing setup."
            )
        if not root.is_absolute() or not root.is_dir():
            raise ConfigError("Choose an existing folder using its absolute path.")
        text = _new_settings_text(root)
        config = parse_config(config_file, text=text)
        _write_atomic(config_file, text, require_absent=True)
        return config


def add_mapping(
    config_file: Path,
    profile: str,
    limit: int,
    rel: str,
    *,
    move_from: str | None = None,
    expected_root: Path | None = None,
    command: list[str] | None = None,
) -> Path | None:
    """Add a profile (if new) and map a repository to it.

    Returns None if the repository is already mapped to this profile, otherwise the backup of the
    previous settings. Refuses to move a repository that is mapped to another profile, unless the
    person agreed to move it from that profile (``move_from``). ``expected_root`` is the root folder the
    person was shown; the checkout must still be there. ``command`` starts the commands in that refusal.
    """
    _validate_profile(profile)
    _check_representable(rel)
    # Hold one lock from the read through the write, so two 'fluffle add' processes cannot both
    # read the same file and let the last write drop the other mapping.
    with file_lock(config_file.with_name(config_file.name + ".lock")):
        original, doc, config = _document(config_file)
        root_unchanged = _root_check(config)

        def check_checkout() -> None:
            root_unchanged()
            if expected_root is not None and not _resolves(config.root, rel):
                raise ConfigError(f"the checkout '{rel}' changed. Nothing changed. Run this again.")

        _refuse_changed_root(config, expected_root)
        check_checkout()
        if rel in config.repos:
            current = config.repos[rel].profile
            if current == profile:
                return None
            if current != move_from:
                raise ConfigError(already_mapped_message(config, rel, profile, limit, command))
        elif move_from is not None:
            raise ConfigError(f"'{rel}' is no longer mapped to profile '{move_from}'. Nothing changed. Run this again.")
        if profile not in config.profiles:
            _refuse_case_twin(config, profile)
            doc.setdefault("profiles", {})[profile] = {"reviews-per-hour": limit, "repos": []}
        _map(doc, rel, profile)
        return _write_config(config_file, original, render_settings(doc), before_publish=check_checkout)[1]


def already_mapped_message(config: Config, rel: str, profile: str, limit: int, command: list[str] | None = None) -> str:
    """Say which profile a repository has and which commands move it to another one.

    ``limit`` is the hourly target asked for a profile that does not exist yet; its add command keeps it.
    ``command`` is fluffle with the global options to keep; by default only the settings file is kept.
    """
    commands = [["map", str(config.root / rel), profile]]
    if profile not in config.profiles:
        # Refuse what 'profile add' would refuse, rather than print a command that cannot work.
        _validate_profile(profile)
        _refuse_case_twin(config, profile)
        check_limit(limit)
        commands.insert(0, ["profile", "add", profile, "--limit", str(limit)])
    prefix = command or ["fluffle", "--config", str(config.config_file)]
    steps = ", then ".join(f"`{' '.join(_shell_quote(part) for part in [*prefix, *step])}`" for step in commands)
    return (
        f"'{rel}' is already mapped to profile '{config.repos[rel].profile}'. Nothing changed. To move it, run {steps}."
    )


def convert_legacy(legacy: Path, config_file: Path) -> tuple[Config, Path]:
    """Write config.toml from an old-format profiles.conf, keeping a copy of the old file in backups.

    The old file stays in place so older Fluffle builds that share the folder keep working.
    """
    try:
        # Resolve once, so the text and its relative folders come from the same file even if a symlink moves.
        source = resolve_path(legacy)
    except (OSError, RuntimeError) as exc:
        raise ConfigError(f"cannot read {legacy}: {exc}") from None
    # Older builds save under this lock. Holding it from the read to the end means a change they make is
    # either converted or made after config.toml exists. A folder we cannot write to cannot hold the lock.
    old_lock = (
        file_lock(source.with_name(source.name + ".lock"))
        if os.access(source.parent, os.W_OK)
        else contextlib.nullcontext()
    )
    with old_lock, file_lock(config_file.with_name(config_file.name + ".lock")):
        try:
            with source.open(encoding="utf-8", newline="") as handle:
                text = handle.read()
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"cannot read {legacy}: {exc}") from None
        doc = legacy_document(text)
        # Relative folders were read from the old file's real location, which a symlink can put elsewhere.
        if source.parent != resolve_path(config_file.parent):
            for key in ("root", "state"):
                if key in doc and not doc[key].startswith("~"):
                    doc[key] = str(source.parent / doc[key])
        if os.path.lexists(config_file):
            raise ConfigError(f"{config_file} already exists; nothing was converted")
        updated = render_settings(doc)
        config = parse_config(config_file, text=updated)

        def refuse_a_changed_source() -> None:
            # Without write access to its folder there was no lock to hold, so another account may have saved.
            if _read_config_text(source) != text:
                raise ConfigError(f"{legacy} changed during the conversion. Run the command again.")

        backup = _write_backup(legacy, text)
        try:
            _write_atomic(config_file, updated, require_absent=True, before_publish=refuse_a_changed_source)
        except BaseException as exc:
            # An interrupt can arrive after config.toml got its name. Then the conversion happened: keep the copy.
            # A ConfigError means another program created that file first, so nothing was converted.
            if isinstance(exc, ConfigError) or not os.path.lexists(config_file):
                with contextlib.suppress(OSError):
                    backup.unlink()
            raise
        return config, backup

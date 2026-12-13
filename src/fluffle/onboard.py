"""Onboard a repository: read the GitHub account from gh, match the repo's owner, and map it to a profile.

The rule is simple. If the repository's GitHub owner is the account gh is signed in as, or an
organization that account belongs to, the repository can be onboarded to a profile named after
that owner without any more questions. Anything else needs an explicit --profile.

Only profiles.conf is changed. CodeRabbit sign-in stays a separate, browser-based step: the
runner cannot tell which CodeRabbit account a browser signs in with, so it asks you to confirm.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from fluffle.config import (
    PROFILE_NAME,
    RESERVED_PROFILE_NAMES,
    Config,
    ConfigError,
    parse_config,
    resolve_path,
    safe_repository_key,
)
from fluffle.gitenv import git_checkout_environment
from fluffle.state import file_lock, restrict

GH_TIMEOUT_SECONDS = 20
# scp-like (git@host:owner/name), ssh:// and https:// remotes. The host may be an SSH alias from ~/.ssh/config.
_REMOTE = re.compile(
    r"^(?:(?:ssh://)?(?:[^@/\s]+@)?(?P<host1>[A-Za-z0-9_.-]+)[:/]"
    r"|https?://(?:[^@/\s]+@)?(?P<host2>[A-Za-z0-9_.-]+)/)"
    r"(?P<owner>[A-Za-z0-9_.-]+)/(?P<name>[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)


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
# Onboarding only ever matches github.com remotes, so every identity query is scoped to that host.
GITHUB_HOST = "github.com"


def _gh(args: list[str], *, merge_stderr: bool = False) -> str:
    if shutil.which("gh") is None:
        raise GhError("GitHub CLI (gh) is not installed. Install it from https://cli.github.com.")
    try:
        proc = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=GH_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise GhError("gh did not answer in time.") from None
    text = proc.stdout + (proc.stderr if merge_stderr else "")
    if proc.returncode != 0 and not merge_stderr:
        raise GhError("gh is not signed in. Run 'gh auth login' to link your GitHub account.")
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


def origin_slug(repo: Path) -> tuple[str, str] | None:
    """(owner, name) of the repository's 'origin' remote on GitHub, if it has one."""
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
    if proc.returncode != 0:
        return None
    return parse_github_remote(proc.stdout)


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


def resolve_repo(root: Path, arg: str, cwd: Path | None = None) -> Path:
    """A repository folder inside root. A relative path is taken from cwd first (if given), then from root."""
    raw = repository_path(arg)
    if raw.is_absolute():
        candidate = raw
    elif cwd is not None and (cwd / raw).is_dir():
        candidate = cwd / raw
    else:
        candidate = root / raw
    candidate = candidate.resolve()
    if not candidate.is_dir():
        raise ConfigError(f"not a folder: {candidate}")
    if not (candidate / ".git").exists():
        raise ConfigError(f"not a Git repository: {candidate}")
    try:
        candidate.relative_to(root)
    except ValueError:
        raise ConfigError(
            f"{candidate} is outside the root folder {root}. "
            "Change 'root' in profiles.conf to a folder that contains it."
        ) from None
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
    operation_error: BaseException | None = None
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        if os.name == "posix":  # pragma: no cover - Windows branch, exercised by the Windows CI job
            os.chmod(tmp, 0o600)
        if before_publish is not None:
            before_publish()
        if expected_current is not None and _read_config_text(path) != expected_current:
            raise ConfigError("The configuration changed. Check the repository again before saving.")
        if require_absent:
            try:
                os.link(tmp, path)
                published = True
            except FileExistsError:
                raise ConfigError(
                    "The configuration was created while saving. Read it again before making changes."
                ) from None
            except OSError:
                try:
                    _rename_no_replace(tmp, path)
                    published = True
                except FileExistsError:
                    raise ConfigError(
                        "The configuration was created while saving. Read it again before making changes."
                    ) from None
        else:
            if publication is not None:
                publication[0] = "uncertain"
            os.replace(tmp, path)
            published = True
            if publication is not None:
                publication[0] = "published"
    except BaseException as exc:
        operation_error = exc
        raise
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            if not published and operation_error is None:  # pragma: no cover - normal writes publish or raise
                raise
            try:
                state = "were published" if published else "were not published"
                print(f"warning: settings {state}, but temporary-file cleanup failed: {exc}", file=sys.stderr)
            except OSError:
                pass


def _write_config(
    config_file: Path, original: str, updated: str, *, before_publish: Callable[[], None] | None = None
) -> Config:
    """Back up and write a config, detecting some concurrent edits on a best-effort basis.

    The lock used by callers coordinates Fluffle writers only. Manual editors do not participate,
    so an edit that lands after the final content check can be overwritten by atomic replacement.
    """
    if _read_config_text(config_file) != original:
        raise ConfigError("The configuration changed. Check the repository again before saving.")
    parsed_update = parse_config(config_file, text=updated)
    backup = config_file.with_name(config_file.name + ".bak")
    fd, staged_name = tempfile.mkstemp(dir=config_file.parent, prefix=f".{backup.name}.", suffix=".tmp")
    os.close(fd)
    staged_backup = Path(staged_name)
    staged_previous: Path | None = None
    preserve_previous_stage = False
    config_published = False
    try:
        _write_atomic(staged_backup, original)
        if backup.exists() or backup.is_symlink():
            fd, previous_name = tempfile.mkstemp(
                dir=config_file.parent, prefix=f".{backup.name}.previous.", suffix=".tmp"
            )
            os.close(fd)
            staged_previous = Path(previous_name)
            if backup.is_symlink():
                staged_previous.unlink()
                os.symlink(backup.readlink(), staged_previous)
            else:
                shutil.copy2(backup, staged_previous)
        if before_publish is not None:
            before_publish()
        # before_publish re-parses the settings file and may see an edit, so compare the content
        # again after it and before the backup is replaced. This narrows the race only: a manual
        # edit made between this read and os.replace is still not detected, because manual
        # editors do not share the Fluffle lock.
        if _read_config_text(config_file) != original:
            raise ConfigError("The configuration changed. Check the repository again before saving.")
        # The backup replacement and the publication share one handler, so any BaseException raised after
        # the backup has been replaced (including Ctrl+C before publication starts) restores the previous backup.
        publication = ["not-published"]
        try:
            os.replace(staged_backup, backup)
            _write_atomic(
                config_file,
                updated,
                expected_current=original,
                publication=publication,
                before_publish=before_publish,
            )
            config_published = True
        except BaseException:
            if publication[0] == "published":
                config_published = True
                raise
            if publication[0] == "uncertain":
                try:
                    current = _read_config_text(config_file)
                except (OSError, UnicodeError, ConfigError) as exc:
                    preserve_previous_stage = staged_previous is not None
                    if preserve_previous_stage:
                        raise ConfigError(
                            "The configuration publication result is unknown. "
                            f"Recover the previous backup from {staged_previous}."
                        ) from exc
                    raise
                if current != original and current != updated:
                    preserve_previous_stage = staged_previous is not None
                    if preserve_previous_stage:
                        raise ConfigError(
                            "The configuration publication result is unknown. "
                            f"Recover the previous backup from {staged_previous}."
                        ) from None
                    raise
                if current == updated:
                    config_published = True
                    raise
            # Keep the staged previous backup if the restore is interrupted, so it can still be recovered.
            preserve_previous_stage = staged_previous is not None
            try:
                if staged_previous is not None:
                    os.replace(staged_previous, backup)
                    staged_previous = None
                else:
                    backup.unlink(missing_ok=True)
            except OSError as exc:
                preserve_previous_stage = staged_previous is not None
                if preserve_previous_stage:
                    raise ConfigError(
                        f"The configuration was not changed, but its previous backup could not be restored. "
                        f"Recover it from {staged_previous}."
                    ) from exc
                raise
            raise
    finally:
        try:
            staged_backup.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            try:
                state = "were published" if config_published else "were not published"
                print(f"warning: settings {state}, but staged backup cleanup failed: {exc}", file=sys.stderr)
            except OSError:
                pass
        if staged_previous is not None and not preserve_previous_stage:
            try:
                staged_previous.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                try:
                    state = "were published" if config_published else "were not published"
                    print(f"warning: settings {state}, but previous backup cleanup failed: {exc}", file=sys.stderr)
                except OSError:
                    pass
    return parsed_update


def _read_config_text(config_file: Path) -> str:
    try:
        with config_file.open(encoding="utf-8", newline="") as handle:
            return handle.read()
    except UnicodeDecodeError as exc:
        raise ConfigError(f"profiles.conf is not valid UTF-8: {exc}") from None


def _validate_config_source(expected_target: Path, expected_source: Path) -> None:
    try:
        source_target = resolve_path(Path(expected_source))
    except (OSError, RuntimeError):
        source_target = None
    if source_target != Path(expected_target):
        raise ConfigError("The settings file changed while saving. Refresh the dashboard and try again.")


def _append_ending(original: str) -> str:
    """Return a line ending suitable for records appended to this config."""
    if "\r" in original:
        return "\r\n" if "\r\n" in original else "\r"
    if "\n" in original:
        return "\n"
    return "\n"


def _check_checkout(config_root: Path, repo: str, expected_path: Path | None, expected_repository: str | None) -> Path:
    """Resolve a submitted repository and refuse it if it no longer matches the checked checkout and key."""
    checkout = resolve_repo(config_root, repo)
    if expected_path is not None and (not expected_path.is_absolute() or checkout != expected_path):
        raise ConfigError("The checkout changed. Check the repository again before saving its mapping.")
    if expected_repository is not None and checkout.relative_to(config_root).as_posix() != expected_repository:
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


def add_profile(
    config_file: Path,
    profile: str,
    limit: int,
    *,
    expected_source: Path | None = None,
    expected_target: Path | None = None,
    validate_config: Callable[[Config], None] | None = None,
) -> Config:
    """Add a profile record without adding a repository mapping.

    ``validate_config`` receives a fresh parse of the file at publish time, so a caller can refuse
    a save if the file changed after its own check.
    """
    _validate_profile(profile)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ConfigError("reviews-per-hour must be a positive integer")
    with file_lock(config_file.with_name(config_file.name + ".lock")):
        original = _read_config_text(config_file)
        config = parse_config(config_file, text=original)
        if profile in config.profiles:
            raise ConfigError(f"profile '{profile}' already exists")
        ending = _append_ending(original)
        text = original if not original or original.endswith(("\n", "\r")) else original + ending

        def validate_source() -> None:
            if expected_source is not None:
                _validate_config_source(expected_target or config_file, expected_source)

        def validate_publish() -> None:
            validate_source()
            if validate_config is not None:
                validate_config(parse_config(config_file))

        validate_source()
        return _write_config(
            config_file,
            original,
            text + f"profile {profile} {limit}{ending}",
            before_publish=validate_publish,
        )


def _check_representable(rel: str) -> None:
    """Refuse a repository key that would not parse back from profiles.conf as the same key."""
    try:
        normalized = safe_repository_key(rel)
    except ConfigError:
        raise ConfigError("This repository path cannot be represented in profiles.conf.") from None
    if normalized != rel or rel.strip() != rel or rel.splitlines() != [rel]:
        raise ConfigError("This repository path cannot be represented in profiles.conf.")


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

        original = _read_config_text(config_file)
        config = parse_config(config_file, text=original)
        config.profile(profile)
        expected_path = Path(expected_checkout) if expected_checkout is not None else None
        checkout = _check_checkout(config.root, repo, expected_path, expected_repository)

        def validate_publish() -> None:
            # Config keeps only the resolved root, so re-resolve the root record. Otherwise a root symlink
            # repointed during staging would pass the checkout check against the old root.
            current_settings = parse_config(config_file)
            if current_settings.root != config.root:
                raise ConfigError("The configured root changed. Check the repository again before saving its mapping.")
            validate_source()
            if validate_config is not None:
                validate_config(current_settings)
            _check_checkout(config.root, repo, expected_path, expected_repository)

        rel = checkout.relative_to(config.root).as_posix()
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

        if current is None:
            ending = _append_ending(original)
            text = original if original.endswith(("\n", "\r")) else original + ending
            return _write_config(
                config_file,
                original,
                text + f"repo {rel} {profile}{ending}",
                before_publish=validate_publish,
            )
        updated_lines: list[str] = []
        for line in original.splitlines(keepends=True):
            parts = line.strip().split(None, 1)
            if parts and parts[0] == "repo":
                # The parser already validated the record, and normalized aliases such as ./app.
                path, _ = parts[1].rsplit(None, 1)
                if PurePosixPath(path.replace("\\", "/")).as_posix() == rel:
                    ending = next(
                        (
                            separator
                            for separator in (
                                "\r\n",
                                "\n",
                                "\r",
                                "\v",
                                "\f",
                                "\x1c",
                                "\x1d",
                                "\x1e",
                                "\x85",
                                "\u2028",
                                "\u2029",
                            )
                            if line.endswith(separator)
                        ),
                        "",
                    )
                    line = f"repo {rel} {profile}{ending}"
            updated_lines.append(line)
        return _write_config(
            config_file,
            original,
            "".join(updated_lines),
            before_publish=validate_publish,
        )


def create_config(config_file: Path, root: Path, *, private_parent: bool = False) -> None:
    """Write a new profiles.conf with a root folder and no profiles yet. Refuses to overwrite."""
    config_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if private_parent and os.name == "posix":
        restrict(config_file.parent, 0o700)
    # The same lock as add_mapping(), held from the existence check through the write. Otherwise a
    # concurrent 'fluffle add' could add a mapping after this check and be replaced by this write.
    with file_lock(config_file.with_name(config_file.name + ".lock")):
        if config_file.exists():
            raise ConfigError(f"{config_file} already exists")
        root_line = _config_root_record(root)
        text = (
            "# profiles.conf written by 'fluffle add'. Edit freely.\n"
            "# root: the folder that contains your repositories\n"
            f"{root_line}\n"
        )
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
                raise ConfigError("profiles.conf already exists. Reload the dashboard before choosing a root.")
            config = parse_config(config_file)
            if config.root.resolve() != root.resolve():
                raise ConfigError(f"The repository root is already configured as {config.root}.")
            return config
        if create is False:
            raise ConfigError("profiles.conf is missing. Restore it or restart the dashboard before changing setup.")
        if not root.is_absolute() or not root.is_dir():
            raise ConfigError("Choose an existing folder using its absolute path.")
        root_line = _config_root_record(root)
        text = (
            "# profiles.conf written by 'fluffle add'. Edit freely.\n"
            "# root: the folder that contains your repositories\n"
            f"{root_line}\n"
        )
        config = parse_config(config_file, text=text)
        _write_atomic(config_file, text, require_absent=True)
        return config


def _config_root_record(root: Path) -> str:
    value = str(root)
    if value != value.strip() or value.splitlines() != [value]:
        return f"root-json {json.dumps(value)}"
    return f"root {value}"


def add_mapping(config_file: Path, profile: str, limit: int, rel: str) -> bool:
    """Add a profile (if new) and a repo line to profiles.conf.

    Returns False if the repository is already mapped to this profile. Refuses to move a
    repository that is mapped to another profile. Keeps a .bak copy and restores it if the
    new file does not parse.
    """
    _validate_profile(profile)
    _check_representable(rel)
    # Hold one lock from the read through validation and any rollback, so two 'fluffle add'
    # processes cannot both read the same file and let the last write drop the other mapping.
    with file_lock(config_file.with_name(config_file.name + ".lock")):
        original = _read_config_text(config_file)
        config = parse_config(config_file, text=original)
        if profile not in config.profiles:
            _validate_profile(profile)
        if rel in config.repos:
            current = config.repos[rel].profile
            if current == profile:
                return False
            raise ConfigError(
                f"'{rel}' is already mapped to profile '{current}'. Remove that 'repo' line first to move it."
            )
        lines: list[str] = []
        if profile not in config.profiles:
            lines.append(f"profile {profile} {limit}")
        lines.append(f"repo {rel} {profile}")

        ending = _append_ending(original)
        separator = "" if original.endswith(("\n", "\r")) or not original else ending
        text = original + separator + ending.join(lines) + ending
        _write_config(config_file, original, text)
        return True

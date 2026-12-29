"""Private storage for reproducible review requests and their profile runs."""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TypeVar
from urllib.parse import urlsplit, urlunsplit

from fluffle import onboard
from fluffle.config import ConfigError
from fluffle.gitenv import MINIMUM_GIT_TEXT, git_checkout_environment, git_path, harden, quoted_git_path
from fluffle.hosted import valid_snapshot
from fluffle.state import State, ensure_private_dir, file_lock, process_started, restrict, utc_iso

T = TypeVar("T")

_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
# Windows refuses to replace or open a file while another handle has it open, so a poll that
# reads runs.json during an atomic replace can fail for a moment. Retry briefly there only.
_WINDOWS_FILE_RETRIES = 50
_WINDOWS_FILE_RETRY_SECONDS = 0.02
_PUBLIC_KEYS = (
    "id",
    "repository",
    "provider_origin",
    "base",
    "head",
    "local",
    "include_untracked",
    "patch_sha256",
    "created_at_utc",
)


def expired_input_message(request_id: str) -> str:
    return (
        f"The saved input for request {request_id} expired and was pruned, so it cannot be reviewed again. "
        "Start a new request with `fluffle request start`."
    )


def validate_request_id(value: object) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise ConfigError("invalid request or run id")
    return value


def _retry_windows_file_busy(operation: Callable[[], T]) -> T:
    """Run a file operation, retrying briefly on Windows when another handle holds the file."""
    if os.name != "nt":
        return operation()
    for _ in range(_WINDOWS_FILE_RETRIES - 1):
        try:
            return operation()
        except PermissionError:
            time.sleep(_WINDOWS_FILE_RETRY_SECONDS)
    return operation()


def _git(repo: Path, *args: str, check: bool = True, environment: dict[str, str] | None = None) -> str:
    try:
        env = git_checkout_environment() if environment is None else environment
        result = subprocess.run(
            ["git", "-C", str(repo), *args], check=check, capture_output=True, text=True, timeout=60, env=env
        )
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", None)
        if isinstance(detail, bytes):
            detail = detail.decode(errors="replace")
        raise ConfigError(f"could not read repository for review request: {(detail or '').strip() or exc}") from None
    return result.stdout


def _git_path(repo: Path, name: str) -> str:
    try:
        return git_path(repo, name, git_checkout_environment())
    except (OSError, subprocess.SubprocessError) as exc:
        raise ConfigError(f"could not read repository for review request: {exc}") from None


def _working_file_environment(repo: Path) -> dict[str, str]:
    """Hardened environment for Git commands that read working files, without the checkout's filter commands."""
    try:
        return git_checkout_environment(repo)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ConfigError(
            f"could not read the repository's Git configuration, so its filter commands cannot be disabled. "
            f"Fluffle needs Git {MINIMUM_GIT_TEXT} or later; check `git config --list` in the checkout: {exc}"
        ) from None


# A line that sets an attribute, not a comment, mentioning the LFS filter.
LFS_ATTRIBUTE_LINE = r"^[[:space:]]*[^#[:space:]].*filter=lfs"


def _reject_uncapturable_content(
    repo: Path, revisions: tuple[str, ...], *, local: bool, include_untracked: bool
) -> None:
    """Refuse content a saved Git pack and patch cannot restore, before anything is saved."""
    lfs_attributes = ["--", ".gitattributes", ":(glob)**/.gitattributes"]
    in_revisions = any(
        _git(repo, "grep", "-l", "-E", "-e", LFS_ATTRIBUTE_LINE, revision, *lfs_attributes, check=False).strip()
        for revision in revisions
    )
    # With --include-untracked, files that gain an LFS attribute only in local edits are saved too.
    scopes = ([], ["--others", "--exclude-standard"]) if local and include_untracked else ([],)
    in_checkout = any(_git(repo, "ls-files", "-z", *scope, "--", ":(attr:filter=lfs)").strip("\0") for scope in scopes)
    if in_revisions or in_checkout:
        raise ConfigError("Review requests cannot save Git LFS files yet. Review this checkout with `fluffle review`.")
    if not local:
        return
    # Status rereads working files, so the checkout's own filter commands are disabled as well.
    status = _git(
        repo,
        "--no-optional-locks",
        "status",
        "--porcelain=v2",
        "-z",
        "--ignore-submodules=none",
        "--untracked-files=" + ("all" if include_untracked else "no"),
        environment=_working_file_environment(repo),
    )
    for entry in status.split("\0"):
        fields = entry.split(" ")
        if fields[0] in {"1", "2"} and len(fields) > 2 and fields[2].startswith("S"):
            if fields[2][2] == "M" or (include_untracked and fields[2][3] == "U"):
                raise ConfigError(
                    "Commit or stash edits inside submodules first. A review request saves only submodule pointers."
                )


def valid_branch(repo: Path, branch: str) -> bool:
    return _git(repo, "check-ref-format", "--branch", branch, check=False).strip() == branch


def _resolve_commit(repo: Path, ref: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
            env=git_checkout_environment(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", None)
        if isinstance(detail, bytes):
            detail = detail.decode(errors="replace")
        raise ConfigError(f"could not resolve request base or head: {(detail or '').strip() or exc}") from None
    return result.stdout.strip()


def _shallow_boundary(repo: Path) -> str:
    if _git(repo, "rev-parse", "--is-shallow-repository").strip() != "true":
        return ""
    shallow_path = _git_path(repo, "shallow")
    try:
        return Path(shallow_path).read_bytes().decode("ascii")
    except OSError as exc:
        raise ConfigError(f"could not read the repository's shallow boundary: {exc}") from None


def _index_stamp(repo: Path) -> tuple[int, int, int]:
    """Detect a Git index replacement, including a checkout that returns to its original HEAD."""
    path = _git_path(repo, "index")
    try:
        info = Path(path).stat()
    except OSError as exc:
        raise ConfigError(f"Could not read the source Git index. Check the checkout and retry: {exc}") from None
    return info.st_ino, info.st_mtime_ns, info.st_ctime_ns


def _public(row: dict) -> dict:
    public = {key: row[key] for key in _PUBLIC_KEYS}
    if row["local"]:
        public["base"] = row["head"]
    if row.get("input_expired_at") is not None:
        public["input_expired_at"] = row["input_expired_at"]
    return public


def _pack_digest(path: Path, object_format: str) -> str:
    """Check Git's pack trailer while computing the transport checksum."""
    with path.open("rb") as pack:
        header = pack.read(12)
        git_hash = hashlib.new(object_format, header, usedforsecurity=False)
        transport_hash = hashlib.sha256(header)
        payload_size = os.fstat(pack.fileno()).st_size - len(header) - git_hash.digest_size
        if len(header) != 12 or not header.startswith(b"PACK") or payload_size < 0:
            raise ConfigError("Saved Git pack has an invalid header. Capture the request again.")
        while payload_size:
            chunk = pack.read(min(payload_size, 1024 * 1024))
            if not chunk:
                raise ConfigError("Saved Git pack was truncated. Capture the request again.")
            git_hash.update(chunk)
            transport_hash.update(chunk)
            payload_size -= len(chunk)
        trailer = pack.read(git_hash.digest_size + 1)
        if trailer != git_hash.digest():
            raise ConfigError("Saved Git pack checksum does not match. Capture the request again.")
        transport_hash.update(trailer)
        return transport_hash.hexdigest()


def _entry_identity(path: Path) -> tuple[int, int] | None:
    """Device and inode of a path, or None when it is missing. A rename keeps both.

    Only a missing entry is None. Any other failure, such as a permission error on the legacy folder, means
    the entry could not be inspected, so migration must stop rather than open a partly migrated store.
    """
    try:
        status = path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigError(
            f"cannot inspect legacy grouped request data at {path} ({exc.strerror or exc}). Fix the permissions of "
            "the state folder, then try again."
        ) from None
    return (status.st_dev, status.st_ino)


class RequestStore:
    def __init__(self, state: State, *, migrate: bool = True, checkout_root: Path | None = None) -> None:
        self.state = state
        self.root = state.data_dir / ".fluffle-requests"
        self.checkout_root = self.root if checkout_root is None else checkout_root
        self.records = self.root / "records"
        self.runs_dir = self.root / "runs"
        self.lock = self.root / ".lock"
        if migrate:
            self._migrate_legacy_root()
        elif not self.records.is_dir():
            legacy = state.data_dir / "requests"
            self.records = legacy / "records"
            self.runs_dir = legacy / "runs"

    def _migrate_legacy_root(self) -> None:
        """Move grouped-store entries out of the profile namespace, preserving profile files."""
        legacy = self.state.data_dir / "requests"
        if not legacy.is_dir():
            return
        entries = [legacy / name for name in ("records", "runs", "packs", ".lock")]
        # Remember each entry's identity, so a rename that another process completed can be recognised.
        existing = [(path, identity) for path in entries if (identity := _entry_identity(path)) is not None]
        if not existing:
            return
        ensure_private_dir(self.root)
        for source, identity in existing:
            self._move_legacy_entry(source, self.root / source.name, identity)

    def _move_legacy_entry(self, source: Path, destination: Path, identity: tuple[int, int]) -> None:
        # Another process may have moved this entry since the listing. Both copies present is a real conflict.
        if source.exists() and destination.exists():
            raise ConfigError("Both legacy and current grouped request data exist; resolve the state migration first.")
        if source.exists():
            try:
                source.replace(destination)
                return
            except FileNotFoundError:
                pass
        # The source is gone. Accept only the very entry we listed, not an unrelated directory that has since
        # appeared at the destination.
        if _entry_identity(destination) != identity:
            raise ConfigError(
                "Legacy grouped request data left the state folder during migration without reaching the current "
                "store. Check the state folder before retrying."
            )

    def _validate_id(self, value: str) -> None:
        validate_request_id(value)

    def _write(self, path: Path, value: object) -> None:
        ensure_private_dir(path.parent)
        fd, name = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(value, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            # Finish every fallible step before publishing, so a raised error means nothing changed.
            restrict(Path(name), 0o600)
            _retry_windows_file_busy(lambda: os.replace(name, path))
        except BaseException:
            # Clean up only before publication. After a successful replace the temp name is gone, and a
            # cleanup error here would hide that the new contents are already visible.
            with contextlib.suppress(OSError):
                Path(name).unlink(missing_ok=True)
            raise

    def create(self, repo: Path, repository: str, **options: object) -> dict:
        return self.create_with_runs(repo, repository, **options)[0]  # type: ignore[arg-type]

    def create_with_runs(
        self,
        repo: Path,
        repository: str,
        *,
        base: str | None = None,
        local: bool = False,
        include_untracked: bool = False,
        profiles: tuple[str, ...] | list[str] = (),
        github_account: str | None = None,
        still_admitted: Callable[[], bool] = lambda: True,
    ) -> tuple[dict, list[dict]]:
        """Save a request and return it with the attempt rows it was saved with.

        `still_admitted` is asked after the last read: if the checkout's Git metadata was swapped, nothing is saved.
        """
        if len(set(profiles)) != len(profiles):
            raise ConfigError("Choose each profile only once.")
        repo = Path(repo).resolve()
        if self.state.root.resolve().is_relative_to(repo):
            raise ConfigError("Move the Fluffle state directory outside the checkout before saving a review request.")
        if _git(repo, "for-each-ref", "--format=%(refname)", "refs/replace/").strip():
            raise ConfigError("Git replacement refs cannot be saved in a review request. Remove them and retry.")
        initial_index = _index_stamp(repo) if local else None
        head = _resolve_commit(repo, "HEAD")
        if local:
            resolved_base = head
            revisions = (head,)
        else:
            if not isinstance(base, str) or not base.strip():
                raise ConfigError("Choose a non-empty base commit or branch for the review request.")
            if "\0" in base:
                raise ConfigError("The base commit or branch cannot contain a NUL character.")
            resolved_base = _resolve_commit(repo, base)
            revisions = (head, resolved_base)
        _reject_uncapturable_content(repo, revisions, local=local, include_untracked=include_untracked)
        branch = _git(repo, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).strip()
        captured_branch = branch
        if branch and not valid_branch(repo, branch):
            branch = ""
        raw_origin = _git(repo, "remote", "get-url", "origin", check=False).strip()
        clean_origin = raw_origin
        if raw_origin.startswith(("http://", "https://")):
            try:
                parts = urlsplit(raw_origin)
                hostname = parts.hostname
                # Accessing .port also validates malformed numeric ports.
                _port = parts.port
                if not hostname or not parts.netloc:
                    raise ValueError("missing host")
                clean_origin = urlunsplit((parts.scheme, hostname, parts.path, "", ""))
            except ValueError:
                clean_origin = ""
        else:
            clean_origin = raw_origin.split("?", 1)[0].split("#", 1)[0]
        parsed = onboard.parse_github_remote(clean_origin) if clean_origin else None
        provider_origin = f"https://github.com/{parsed[0]}/{parsed[1]}" if parsed else ""
        if include_untracked and not local:
            raise ConfigError("Include untracked files only together with local edits.")
        patch = self._capture_patch(repo, head, include_untracked) if local else b""
        shallow = _shallow_boundary(repo)
        request_id = "req-" + hashlib.sha256(os.urandom(32)).hexdigest()[:32]
        row = {
            "id": request_id,
            "repository": repository,
            "provider_origin": provider_origin,
            "base": resolved_base,
            "head": head,
            "local": local,
            "include_untracked": include_untracked,
            "patch_sha256": hashlib.sha256(patch).hexdigest() if local else None,
            "created_at_utc": utc_iso(),
            "branch": branch,
            "shallow": shallow,
            "object_format": _git(repo, "rev-parse", "--show-object-format").strip(),
        }
        if github_account is not None:
            row["github_account"] = github_account
        ensure_private_dir(self.records)
        with tempfile.TemporaryDirectory(prefix=".capture-", dir=self.records) as staging:
            target = Path(staging) / "input"
            target.mkdir(mode=0o700)
            row["pack_sha256"] = self._save_pack(repo, target / "objects.pack", row)
            if local:
                (target / "changes.patch").write_bytes(patch)
            self._write(target / "request.json", row)
            runs = self._new_runs(request_id, profiles, None)
            self._write(target / "runs.json", runs)
            current_head = _resolve_commit(repo, "HEAD")
            current_branch = _git(repo, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).strip()
            current_index = _index_stamp(repo) if local else None
            if current_head != head or current_branch != captured_branch or current_index != initial_index:
                raise ConfigError("The checkout moved while saving the request. Start the request again.")
            _reject_uncapturable_content(repo, revisions, local=local, include_untracked=include_untracked)
            if local and self._capture_patch(repo, head, include_untracked) != patch:
                raise ConfigError("Local changes moved while saving the request. Start the request again.")
            if _shallow_boundary(repo) != shallow:
                raise ConfigError("The shallow checkout changed while saving the request. Start the request again.")
            if not still_admitted():
                raise ConfigError("The checkout's Git metadata changed while saving, so no request was saved.")
            target.rename(self.records / request_id)
        return _public(row), runs

    def _save_pack(self, repo: Path, target: Path, row: dict) -> str:
        """Generate one pack for the same repository, revisions, and shallow boundary."""
        inputs = [row[field] for field in ("repository", "head", "base", "object_format", "shallow")]
        key = hashlib.sha256(json.dumps(inputs).encode()).hexdigest()
        cache = self.root / "packs"
        ensure_private_dir(cache)
        saved = cache / f"{key}.pack"
        with file_lock(cache / f"{key}.lock", timeout=310):
            if _shallow_boundary(repo) != row["shallow"]:
                raise ConfigError("The shallow checkout changed while saving the request. Start the request again.")
            digest = None
            if saved.is_file():
                try:
                    digest = _pack_digest(saved, row["object_format"])
                except ConfigError:
                    saved.unlink()
            if digest is None:
                boundary_file = target.with_name("pack-shallow")
                if row["shallow"]:
                    boundary_file.write_bytes(row["shallow"].encode("ascii"))
                git_env = {
                    **git_checkout_environment(),
                    "GIT_SHALLOW_FILE": str(boundary_file) if row["shallow"] else "",
                }
                with target.open("wb") as pack:
                    try:
                        subprocess.run(
                            ["git", "-C", str(repo), "pack-objects", "--revs", "--stdout"],
                            input=f"{row['head']}\n{row['base']}\n".encode(),
                            check=True,
                            stdout=pack,
                            stderr=subprocess.PIPE,
                            timeout=300,
                            env=git_env,
                        )
                    except subprocess.SubprocessError as exc:
                        raise ConfigError(f"could not capture request Git objects: {exc}") from None
                    pack.flush()
                    os.fsync(pack.fileno())
                if _shallow_boundary(repo) != row["shallow"]:
                    target.unlink(missing_ok=True)
                    raise ConfigError("The shallow checkout changed while saving the request. Start the request again.")
                boundary_file.unlink(missing_ok=True)
                restrict(target, 0o600)
                digest = _pack_digest(target, row["object_format"])
                target.replace(saved)
            # Each request still owns an independent directory entry. Removing a cache
            # entry cannot invalidate any saved request, including older layouts.
            try:
                os.link(saved, target)
            except OSError:
                shutil.copyfile(saved, target)
                restrict(target, 0o600)
            if _shallow_boundary(repo) != row["shallow"]:
                target.unlink(missing_ok=True)
                raise ConfigError("The shallow checkout changed while saving the request. Start the request again.")
            return digest

    def _capture_patch(self, repo: Path, head: str, include_untracked: bool) -> bytes:
        with tempfile.TemporaryDirectory(prefix="fluffle-index-") as index_dir:
            source = _git_path(repo, "index")
            index = Path(index_dir) / "index"
            objects = Path(index_dir) / "objects"
            info = objects / "info"
            info.mkdir(parents=True)
            source_objects = quoted_git_path(_git_path(repo, "objects"))
            (info / "alternates").write_bytes(os.fsencode(source_objects) + b"\n")
            env = {
                # `add` rereads working files; disable the checkout's own filter commands.
                **_working_file_environment(repo),
                "GIT_INDEX_FILE": str(index),
                "GIT_OBJECT_DIRECTORY": str(objects),
            }

            def indexed(*args: str, input: bytes | None = None) -> bytes:
                return subprocess.run(
                    ["git", "-C", str(repo), *args],
                    check=True,
                    capture_output=True,
                    env=env,
                    timeout=120,
                    input=input,
                ).stdout

            def gitlink_paths() -> set[bytes]:
                entries = indexed("ls-files", "--stage", "-z").split(b"\0")
                return {entry.partition(b"\t")[2] for entry in entries if entry.startswith(b"160000 ")}

            def staged_gitlinks() -> list[bytes]:
                entries = {
                    entry.partition(b"\t")[2]: entry
                    for entry in indexed("ls-files", "--stage", "-z").split(b"\0")
                    if entry.startswith(b"160000 ")
                }
                if not entries:
                    return []
                committed = {
                    entry.partition(b"\t")[2]: entry.partition(b"\t")[0].split()[2]
                    for entry in indexed("ls-tree", "-r", "-z", head).split(b"\0")
                    if entry.startswith(b"160000 ")
                }
                # Keep a deliberately staged pointer. Otherwise take the initialized
                # submodule's current pointer when Git stages the parent working tree.
                return [entry for name, entry in entries.items() if entry.split()[1] != committed.get(name)]

            try:
                index_mtime = Path(source).stat().st_mtime_ns
                shutil.copyfile(source, index)
                # Git uses the index mtime to decide when stat information can hide same-tick edits.
                os.utime(index, ns=(index_mtime, index_mtime))
                if indexed("ls-files", "--unmerged"):
                    raise ConfigError("Resolve Git index conflicts before saving local changes.")
                for entry in indexed("ls-files", "-v", "-z").split(b"\0"):
                    if entry.startswith(b"S ") or entry[:1].islower():
                        raise ConfigError(
                            "The Git index hides worktree changes. Use a full checkout and clear skip-worktree "
                            "or assume-unchanged flags before saving local edits."
                        )
                gitlinks = staged_gitlinks()
                # Admission checked the submodules in this index. Any other repository that Git picks up from the
                # working tree could be one from elsewhere on the host.
                admitted = gitlink_paths()
                indexed("add", "-A" if include_untracked else "-u", "--", ".")
                if gitlink_paths() - admitted:
                    raise ConfigError(
                        "Cannot include an untracked nested Git repository in a review request. "
                        "Commit it separately or add its contents as regular files."
                    )
                if gitlinks:
                    indexed("update-index", "-z", "--index-info", input=b"\0".join(gitlinks) + b"\0")
                return indexed(
                    "diff",
                    "--cached",
                    "--binary",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--no-color",
                    "--src-prefix=a/",
                    "--dst-prefix=b/",
                    "--unified=3",
                    "--ignore-submodules=none",
                    "--submodule=short",
                    head,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise ConfigError(f"could not save local changes for review: {exc}") from None

    def _read(self, request_id: str) -> dict:
        self._validate_id(request_id)
        try:
            row = json.loads((self.records / request_id / "request.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise ConfigError(f"unknown request: {request_id}") from None
        except (OSError, UnicodeError, ValueError, RecursionError) as exc:
            raise ConfigError(f"saved request '{request_id}' is unreadable: {exc}") from None
        if not isinstance(row, dict):
            raise ConfigError(f"saved request '{request_id}' must be a JSON object")
        missing = [key for key in _PUBLIC_KEYS if key not in row]
        if missing:
            raise ConfigError(f"saved request '{request_id}' is missing required fields")
        if row["id"] != request_id:
            raise ConfigError(f"saved request '{request_id}' has a mismatched ID")
        for key in ("id", "repository", "provider_origin", "base", "head", "created_at_utc"):
            if not isinstance(row[key], str):
                raise ConfigError(f"saved request '{request_id}' has an invalid {key}")
        if type(row["local"]) is not bool or type(row["include_untracked"]) is not bool:
            raise ConfigError(f"saved request '{request_id}' has invalid scope flags")
        if row["patch_sha256"] is not None and not isinstance(row["patch_sha256"], str):
            raise ConfigError(f"saved request '{request_id}' has an invalid patch checksum")
        if row.get("input_expired_at") is not None and not isinstance(row["input_expired_at"], str):
            raise ConfigError(f"saved request '{request_id}' has an invalid input expiry")
        return row

    def read(self, request_id: str) -> dict:
        return _public(self._read(request_id))

    def list(self, on_invalid: Callable[[str], None] | None = None) -> list[dict]:
        """Return valid saved requests, warning and continuing past damaged records."""
        rows = []
        for path in self.records.glob("req-*/request.json"):
            request_id = path.parent.name
            try:
                rows.append(self.read(request_id))
            except ConfigError:
                warning = f"Skipping invalid saved request {request_id}/request.json."
                if on_invalid is None:
                    print(f"warning: {warning}", file=sys.stderr)
                else:
                    on_invalid(warning)
        return sorted(rows, key=lambda row: row["created_at_utc"], reverse=True)

    @contextmanager
    def materialize(self, request_id: str) -> Iterator[Path]:
        row = self._read(request_id)
        if row.get("input_expired_at") is not None:
            raise ConfigError(expired_input_message(request_id))
        saved = self.records / request_id
        patch = b""
        environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        environment.update(GIT_ATTR_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        environment = harden(environment)
        frozen_git = functools.partial(_git, environment=environment)
        with tempfile.TemporaryDirectory(prefix="checkout-", dir=self.checkout_root) as temp:
            try:
                if row["patch_sha256"] is not None:
                    patch = (saved / "changes.patch").read_bytes()
                    if hashlib.sha256(patch).hexdigest() != row["patch_sha256"]:
                        raise ConfigError("request patch checksum does not match")
                target = Path(temp) / "repo"
                frozen_git(
                    Path(temp), "init", "-q", "--template=", f"--object-format={row['object_format']}", str(target)
                )
                frozen_git(target, "config", "core.hooksPath", str(Path(temp) / "disabled-hooks"))
                # Ignore host attributes and line-ending defaults while honoring the saved .gitattributes.
                frozen_git(target, "config", "core.attributesFile", os.devnull)
                frozen_git(target, "config", "core.autocrlf", "false")
                frozen_git(target, "config", "core.eol", "lf")
                pack_path = saved / "objects.pack"
                digest = _pack_digest(pack_path, row["object_format"])
                if row.get("pack_sha256", digest) != digest:
                    raise ConfigError("Saved Git pack does not match the request. Capture the request again.")
                with pack_path.open("rb") as pack:
                    subprocess.run(
                        ["git", "-C", str(target), "index-pack", "--stdin"],
                        stdin=pack,
                        check=True,
                        capture_output=True,
                        timeout=300,
                        env=environment,
                    )
                shallow = row.get("shallow", "")
                if shallow:
                    (target / ".git" / "shallow").write_bytes(shallow.encode("ascii"))
                branch = row["branch"]
                if branch:
                    frozen_git(target, "checkout", "--quiet", "-b", branch, row["head"])
                else:
                    frozen_git(target, "checkout", "--quiet", "--detach", row["head"])
                if row["provider_origin"]:
                    frozen_git(target, "remote", "add", "origin", row["provider_origin"])
                # CodeRabbit's uncommitted mode looks up a base branch even with --base-commit.
                base_branch = "fluffle-base-commit" if branch.split("/", 1)[0] == "fluffle-base" else "fluffle-base"
                materialized_base = row["head"] if row["local"] else row["base"]
                frozen_git(target, "update-ref", f"refs/heads/{base_branch}", materialized_base)
                remote_base = f"refs/remotes/origin/{base_branch}"
                frozen_git(target, "update-ref", remote_base, materialized_base)
                frozen_git(target, "symbolic-ref", "refs/remotes/origin/HEAD", remote_base)
                frozen_git(target, "config", "coderabbit.baseBranch", base_branch)
                if patch:
                    subprocess.run(
                        ["git", "-C", str(target), "apply", "--index", "--binary", "--whitespace=nowarn", "-"],
                        input=patch,
                        check=True,
                        capture_output=True,
                        timeout=120,
                        env=environment,
                    )
            except (OSError, subprocess.SubprocessError) as exc:
                raise ConfigError(f"could not restore request Git objects or patch: {exc}") from None
            yield target

    def _new_runs(
        self, request_id: str, profiles: tuple[str, ...] | list[str], retry_of: str | None, provider: str = "coderabbit"
    ) -> list[dict]:
        own_start = process_started(os.getpid())
        return [
            {
                "id": "run-" + hashlib.sha256(os.urandom(32)).hexdigest()[:32],
                "request_id": request_id,
                "provider": provider,
                "profile": profile,
                "status": "pending",
                "launch_pid": os.getpid(),
                "launch_started": own_start,
                "reason": None,
                "retry_of": retry_of,
                "created_at_utc": utc_iso(),
            }
            for profile in profiles
        ]

    def add_runs(
        self, request_id: str, profiles: list[str], *, retry_of: str | None = None, provider: str = "coderabbit"
    ) -> list[dict]:
        self.read(request_id)
        if len(set(profiles)) != len(profiles):
            raise ConfigError("Choose each profile only once.")
        if retry_of is not None:
            self._validate_id(retry_of)
        added = self._new_runs(request_id, profiles, retry_of, provider)
        with file_lock(self.lock):
            # Checked under the lock that `fluffle prune` holds while it removes saved input.
            if self._read(request_id).get("input_expired_at") is not None:
                raise ConfigError(expired_input_message(request_id))
            rows = self.runs(request_id)
            same_provider = [row for row in rows if row.get("provider", "coderabbit") == provider]
            # One active attempt per provider and profile: a second tab or a repeated click must not spend quota twice.
            busy = sorted(
                {row["profile"] for row in same_provider if row["status"] in {"pending", "running"}} & set(profiles)
            )
            if busy:
                raise ConfigError(f"Profile {', '.join(busy)} already has an attempt in progress for this request.")
            cleanup_blocked = sorted(
                {
                    row["profile"]
                    for row in same_provider
                    if row["profile"] in profiles
                    and row["status"] in {"failure", "stopped", "refused"}
                    and row.get("docker_cleanup_confirmed") is not True
                    and ("execution_claim" in row or "worker_pid" in row)
                }
            )
            if cleanup_blocked:
                raise ConfigError(
                    f"Profile {', '.join(cleanup_blocked)} has a previous attempt with unconfirmed Docker cleanup."
                )
            self._write(self.records / request_id / "runs.json", [*rows, *added])
        return added

    def expire_input(self, request_id: str, stamp: str) -> list[str]:
        """Delete a request's saved Git pack and patch and record when. The caller holds ``self.lock``.

        The request and its attempts stay, so history still lists them. Returns the removed file names.
        """
        row = self._read(request_id)
        # Record the expiry first: an interrupted prune then leaves a request that says so, not a broken one.
        if row.get("input_expired_at") is None:
            self._write(self.records / request_id / "request.json", {**row, "input_expired_at": stamp})
        removed = []
        for name in ("objects.pack", "changes.patch"):
            path = self.records / request_id / name
            if path.is_symlink() or path.is_file():
                path.unlink()  # a symlink is removed itself; its target is never touched
                removed.append(name)
        return removed

    def _check_hosted_target(self, request_id: str, result: dict) -> None:
        request = self.read(request_id)
        pull = result["pull_request"]
        origin = f"https://github.com/{result['repository']}"
        if (
            request["local"]
            or request["provider_origin"].lower() != origin.lower()
            or pull["url"].lower() != f"{origin}/pull/{pull['number']}".lower()
            or (request["base"], request["head"]) != (pull["base"], pull["head"])
        ):
            raise ConfigError("Choose a committed request with the same GitHub repository, base and head as the PR.")

    def save_hosted(self, request_id: str, result: dict) -> None:
        """Keep GitHub evidence separate from the frozen input sent to workers and from runnable attempts."""
        self._validate_id(request_id)
        with file_lock(self.lock):
            self._check_hosted_target(request_id, result)
            if not result["reviews"]:
                raise ConfigError("No app review to save. Check GitHub and try again later.")
            snapshot = {**result, "saved_at_utc": utc_iso()}
            if not valid_snapshot(snapshot):
                raise ConfigError("GitHub returned incomplete app reviews. Check the PR and try again later.")
            self._write(self.records / request_id / "hosted.json", snapshot)

    def hosted(self, request_id: str) -> dict | None:
        self._validate_id(request_id)
        path = self.records / request_id / "hosted.json"
        try:
            snapshot = json.loads(_retry_windows_file_busy(lambda: path.read_text(encoding="utf-8")))
            if not valid_snapshot(snapshot):
                raise ValueError("invalid app review snapshot")
            self._check_hosted_target(request_id, snapshot)
            return snapshot
        except FileNotFoundError:
            return None
        except (ValueError, RecursionError) as exc:
            raise ConfigError("Cannot read app reviews. Replace or remove this request's hosted.json.") from exc

    def runs(self, request_id: str) -> list[dict]:
        self._validate_id(request_id)
        path = self.records / request_id / "runs.json"
        try:
            return json.loads(_retry_windows_file_busy(lambda: path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            # Retain grouped acceptance records from the previous development layout.
            try:
                return json.loads((self.runs_dir / f"{request_id}.json").read_text(encoding="utf-8"))
            except FileNotFoundError:
                return []

    def transfer_launch(self, request_id: str, run_ids: set[str], worker_pid: int) -> None:
        """Hand all still-pending attempts to the worker before it can claim them."""
        worker_start = process_started(worker_pid)
        with file_lock(self.lock):
            rows = self.runs(request_id)
            for row in rows:
                if row["id"] in run_ids and row["status"] == "pending":
                    row["launch_pid"] = worker_pid
                    row["launch_started"] = worker_start
            self._write(self.records / request_id / "runs.json", rows)

    def update_run(self, request_id: str, run_id: str, **fields: object) -> dict:
        self._validate_id(request_id)
        self._validate_id(run_id)
        with file_lock(self.lock):
            rows = self.runs(request_id)
            for row in rows:
                if row["id"] == run_id:
                    row.update(fields)
                    self._write(self.records / request_id / "runs.json", rows)
                    return row
        raise ConfigError(f"unknown run: {run_id}")

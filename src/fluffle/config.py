"""Parsing and validation for profiles.conf."""

from __future__ import annotations

import json
import re
import stat
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

# Profile names must start with a letter, digit or '_'.
PROFILE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}")
RESERVED_PROFILE_NAMES = frozenset({"evidence"})
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")


class ConfigError(ValueError):
    """Raised when profiles.conf is missing, malformed, or inconsistent."""


@dataclass(frozen=True)
class Profile:
    name: str
    limit: int  # review target per rolling hour


@dataclass(frozen=True)
class RepoMapping:
    path: str  # POSIX path relative to the root directory
    profile: str


@dataclass(frozen=True)
class RunnerLimits:
    """Docker resource limits for CodeRabbit runner containers. None turns that limit off."""

    memory: str | None = "4g"  # Docker --memory, a whole number of megabytes ("m") or gigabytes ("g")
    cpus: str | None = "2"  # Docker --cpus
    pids: int | None = 1024  # Docker --pids-limit


DEFAULT_RUNNER_LIMITS = RunnerLimits()
_MEMORY = re.compile(r"([1-9][0-9]{0,6})([mg])")
_CPUS = re.compile(r"[0-9]{1,4}(?:\.[0-9]{1,2})?")
_PIDS = re.compile(r"[1-9][0-9]{0,6}")
_LIMIT_HELP = (
    "expected 'runner-limits memory=<size> cpus=<number> pids=<count>', with any of the three keys; "
    "for example 'runner-limits memory=4g cpus=2 pids=1024'. Use 'none' to turn one limit off"
)


def parse_runner_limits(rest: str, lineno: int) -> RunnerLimits:
    """Parse the value of a 'runner-limits' record. Keys left out keep their defaults."""
    where = f"line {lineno}: "
    tokens = rest.split()
    if not tokens:
        raise ConfigError(f"{where}{_LIMIT_HELP}")
    values: dict[str, str | int | None] = {}
    for token in tokens:
        key, sep, value = token.partition("=")
        if not sep or key not in {"memory", "cpus", "pids"}:
            raise ConfigError(f"{where}unknown runner limit '{token}': {_LIMIT_HELP}")
        if key in values:
            raise ConfigError(f"{where}runner limit '{key}' is set more than once; keep one")
        value = value.lower()
        if value == "none":
            values[key] = None
        elif key == "memory":
            match = _MEMORY.fullmatch(value)
            if not match or (match[2] == "m" and int(match[1]) < 6):
                raise ConfigError(
                    f"{where}runner memory must be a whole number of megabytes or gigabytes, at least 6m, "
                    f"such as 4g or 3072m, or 'none'; got '{value}'"
                )
            values[key] = value
        elif key == "cpus":
            if not _CPUS.fullmatch(value) or float(value) < 0.01:
                raise ConfigError(
                    f"{where}runner cpus must be a number of CPUs from 0.01, with at most two decimals, "
                    f"such as 2 or 1.5, or 'none'; got '{value}'"
                )
            values[key] = value
        else:
            if not _PIDS.fullmatch(value):
                raise ConfigError(
                    f"{where}runner pids must be a positive whole number of processes, such as 1024, "
                    f"or 'none'; got '{value}'"
                )
            values[key] = int(value)
    return replace(DEFAULT_RUNNER_LIMITS, **values)


@dataclass(frozen=True)
class Config:
    config_file: Path
    root: Path
    profiles: dict[str, Profile]
    repos: dict[str, RepoMapping]
    state_dir: Path | None = None  # from a 'state' record; None means the default location
    docker_context: str | None = None  # from a 'context' record; None means the active Docker context
    source_path: Path | None = None  # stable settings pathname before resolving symlinks
    runner_limits: RunnerLimits = DEFAULT_RUNNER_LIMITS  # from a 'runner-limits' record

    def profile(self, name: str) -> Profile:
        try:
            return self.profiles[name]
        except KeyError:
            raise ConfigError(f"Unknown profile '{name}'. Run 'fluffle list' to see configured profiles.") from None


def check_profile_name(name: str, lineno: int = 0) -> None:
    """Refuse a profile name that profiles.conf cannot hold, whether it is being created or loaded."""
    where = f"line {lineno}: " if lineno else ""
    if name.startswith("-"):
        raise ConfigError(f"{where}profile '{name}' cannot start with '-'; rename it in profiles.conf")
    if not PROFILE_NAME.fullmatch(name):
        raise ConfigError(
            f"{where}invalid profile name '{name}': start with a letter, digit or '_', "
            "then use letters, digits, '-' and '_'"
        )
    if name.casefold() in RESERVED_PROFILE_NAMES:
        raise ConfigError(
            f"{where}profile name '{name}' is reserved for Fluffle state; choose another name. "
            "For an existing profile, follow the README migration instructions. "
            "Leave indexed reports and evidence in place."
        )


def safe_repository_key(raw: str, lineno: int = 0) -> str:
    normalized = raw.replace("\\", "/")
    if not normalized or normalized.startswith("/") or _WINDOWS_DRIVE.match(normalized):
        raise ConfigError(f"line {lineno}: repository path must be relative to root: {raw}")
    parts = PurePosixPath(normalized).parts
    if not parts or any(part == ".." for part in parts):
        raise ConfigError(f"line {lineno}: unsafe repository path: {raw}")
    return "/".join(parts)


def resolve_path(path: Path) -> Path:
    """Resolve a path, raising OSError or RuntimeError on a symlink loop on every supported Python.

    Python 3.13 and newer return the loop's own path from a non-strict resolve, so loops are
    detected with a strict resolve. A missing path is not a loop: callers report it when they read it.
    """
    try:
        return path.resolve(strict=True)
    except FileNotFoundError:
        return path.resolve()


def parse_config(path: Path, *, text: str | None = None) -> Config:
    """Read and validate a profiles.conf file.

    Format (one record per line, '#' starts a comment):

        root <absolute-or-config-relative directory>
        profile <name> <reviews-per-hour>
        repo <path-relative-to-root> <profile-name>
        runner-limits [memory=<size>] [cpus=<number>] [pids=<count>]
    """
    try:
        source_path = Path(path).expanduser().absolute()
        config_file = resolve_path(source_path)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError(f"cannot resolve settings path {path}: {exc}") from None
    if text is None:
        try:
            text = config_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"cannot read {config_file}: {exc}") from None

    root_raw: str | None = None
    state_raw: str | None = None
    context_raw: str | None = None
    runner_limits: RunnerLimits | None = None
    profiles: dict[str, Profile] = {}
    repo_rows: list[tuple[int, str, str]] = []

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        kind = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""

        if kind in {"root", "root-json"}:
            if root_raw is not None:
                raise ConfigError(f"line {lineno}: root is declared more than once")
            if not rest:
                raise ConfigError(f"line {lineno}: root needs a directory")
            if kind == "root-json":
                try:
                    root_raw = json.loads(rest)
                except (ValueError, RecursionError):
                    raise ConfigError(f"line {lineno}: root must be a valid path") from None
                if not isinstance(root_raw, str):
                    raise ConfigError(f"line {lineno}: root must be a valid path")
                if not root_raw:
                    raise ConfigError(f"line {lineno}: root needs a directory")
            else:
                root_raw = rest
            if "\0" in root_raw:
                raise ConfigError(f"line {lineno}: root must be a valid path")
        elif kind == "state":
            if state_raw is not None:
                raise ConfigError(f"line {lineno}: state is declared more than once")
            if not rest:
                raise ConfigError(f"line {lineno}: state needs a directory")
            state_raw = rest
        elif kind == "context":
            if context_raw is not None:
                raise ConfigError(f"line {lineno}: context is declared more than once")
            if not rest or len(rest.split()) != 1:
                raise ConfigError(f"line {lineno}: expected 'context <docker-context-name>'")
            context_raw = rest
        elif kind == "runner-limits":
            if runner_limits is not None:
                raise ConfigError(
                    f"line {lineno}: runner-limits is declared more than once; put every limit on one line"
                )
            runner_limits = parse_runner_limits(rest, lineno)
        elif kind == "profile":
            tokens = rest.split()
            if len(tokens) != 2:
                raise ConfigError(f"line {lineno}: expected 'profile <name> <reviews-per-hour>'")
            name, limit_text = tokens
            check_profile_name(name, lineno)
            if name in profiles:
                raise ConfigError(f"line {lineno}: duplicate profile '{name}'")
            # macOS and Windows defaults fold case, so 'TeamA' and 'teama' would share one
            # credential folder and one report folder.
            for existing in profiles:
                if existing.casefold() == name.casefold():
                    raise ConfigError(
                        f"line {lineno}: profile '{name}' differs from '{existing}' only by case; "
                        "rename one of them in profiles.conf"
                    )
            try:
                limit = int(limit_text)
            except ValueError:
                limit = 0
            if limit < 1:
                raise ConfigError(f"line {lineno}: reviews-per-hour must be a positive integer")
            profiles[name] = Profile(name=name, limit=limit)
        elif kind == "repo":
            tokens = rest.rsplit(None, 1)
            if len(tokens) != 2:
                raise ConfigError(f"line {lineno}: expected 'repo <path> <profile>'")
            check_profile_name(tokens[1], lineno)
            repo_rows.append((lineno, tokens[0], tokens[1]))
        else:
            raise ConfigError(f"line {lineno}: unknown record '{kind}'")

    if root_raw is None:
        raise ConfigError("missing 'root <directory>' record")
    try:
        root = Path(root_raw).expanduser()
        if not root.is_absolute():
            root = config_file.parent / root
        root = root.resolve()
        root_mode = root.stat().st_mode
    except FileNotFoundError:
        raise ConfigError(f"root directory does not exist: {root}") from None
    except OSError as exc:
        raise ConfigError(
            f"root is not accessible: {exc}. Check that this user can read that directory, "
            "or point 'root' in profiles.conf at a directory this user can read."
        ) from None
    except (RuntimeError, ValueError) as exc:
        raise ConfigError(f"root is not a usable directory: {exc}") from None
    if not stat.S_ISDIR(root_mode):
        raise ConfigError(f"root is not a directory: {root}. Point 'root' in profiles.conf at a directory.")

    repos: dict[str, RepoMapping] = {}
    for lineno, raw_path, profile_name in repo_rows:
        rel = safe_repository_key(raw_path, lineno)
        if profile_name not in profiles:
            raise ConfigError(f"line {lineno}: repo maps to undefined profile '{profile_name}'")
        if rel in repos:
            raise ConfigError(f"line {lineno}: duplicate repository mapping '{rel}'")
        repos[rel] = RepoMapping(path=rel, profile=profile_name)

    state_dir: Path | None = None
    if state_raw is not None:
        try:
            state_dir = Path(state_raw).expanduser()
            if not state_dir.is_absolute():
                state_dir = config_file.parent / state_dir
            state_dir = state_dir.resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise ConfigError(f"state is not a usable directory: {exc}") from None

    return Config(
        config_file=config_file,
        root=root,
        profiles=profiles,
        repos=repos,
        state_dir=state_dir,
        docker_context=context_raw,
        source_path=source_path,
        runner_limits=runner_limits or DEFAULT_RUNNER_LIMITS,
    )

"""Parsing, validation and writing of the settings file (config.toml), and conversion from profiles.conf."""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
import tomllib
import unicodedata
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

# Profile names must start with a letter, digit or '_'.
PROFILE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}")
RESERVED_PROFILE_NAMES = frozenset({"evidence"})
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")


class ConfigError(ValueError):
    """Raised when the settings file is missing, malformed, or inconsistent."""


@dataclass(frozen=True)
class Profile:
    name: str
    limit: int  # review target per rolling hour


@dataclass(frozen=True)
class RepoMapping:
    path: str  # POSIX path relative to the root directory
    profile: str
    scope: str | None = None
    base: str | None = None
    request_profiles: tuple[str, ...] = ()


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
    where = f"line {lineno}: " if lineno else "runner-limits: "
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
    state_dir: Path | None = None  # from the 'state' setting; None means the default location
    docker_context: str | None = None  # from the 'context' setting; None means the active Docker context
    source_path: Path | None = None  # stable settings pathname before resolving symlinks
    runner_limits: RunnerLimits = DEFAULT_RUNNER_LIMITS  # from the [runner-limits] table

    def profile(self, name: str) -> Profile:
        try:
            return self.profiles[name]
        except KeyError:
            advice = f"Run `{settings_command(self.config_file, 'list')}` to see configured profiles"
            twin = next((known for known in self.profiles if known.casefold() == name.casefold()), None)
            if twin is not None:
                advice = f"Use '{twin}', which differs only by case"
            elif PROFILE_NAME.fullmatch(name) and name.casefold() not in RESERVED_PROFILE_NAMES:
                add = settings_command(self.config_file, f"profile add {_shell_quote(name)}")
                advice += f", or `{add}` to add it"
            raise ConfigError(f"Unknown profile '{name}'. {advice}.") from None


def check_profile_name(name: str, lineno: int = 0) -> None:
    """Refuse a profile name that the settings file cannot hold, whether it is being created or loaded."""
    where = f"line {lineno}: " if lineno else ""
    if name.startswith("-"):
        raise ConfigError(f"{where}profile '{name}' cannot start with '-'; rename it in the settings file")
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
    where = f"line {lineno}: " if lineno else ""
    normalized = raw.replace("\\", "/")
    if not normalized or normalized.startswith("/") or _WINDOWS_DRIVE.match(normalized):
        raise ConfigError(f"{where}repository path must be relative to root: {raw}")
    parts = PurePosixPath(normalized).parts
    if not parts or any(part == ".." for part in parts):
        raise ConfigError(f"{where}unsafe repository path: {raw}")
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


def same_name(one: str, other: str) -> bool:
    """True when a disk that ignores case or accent encoding could treat these names as one."""
    return unicodedata.normalize("NFC", one).casefold() == unicodedata.normalize("NFC", other).casefold()


def same_folder(one: Path, other: Path) -> bool:
    try:
        return os.path.samefile(one, other)
    except OSError:
        return False


def spelled_on_disk(folder: Path, start: Path | None = None) -> Path:
    """The same folder, with each name below start (default: the drive) as its parent folder lists it."""
    spelled = start or Path(folder.anchor)
    for name in folder.relative_to(spelled).parts:
        try:
            names = os.listdir(spelled)
        except OSError:
            names = [name]
        if name not in names:
            twins = (item for item in names if same_name(item, name) and same_folder(spelled / item, spelled / name))
            name = next(twins, name)
        spelled /= name
    return spelled


def same_entry(one: Path, other: Path, root: Path) -> bool:
    """True when two paths under root are one folder by its own name: a link and its target are two.

    Compares text, because Windows paths ignore case even in a folder that is case-sensitive.
    """
    one, other = spelled_on_disk(one, root), spelled_on_disk(other, root)
    if str(one) == str(other):
        return True
    # A folder that can be entered but not listed hides how its entries are spelled, so compare the entries there.
    for left, right in zip((one, *one.parents), (other, *other.parents), strict=False):
        if left.name != right.name and (_can_list(left.parent) or not _same_unlisted_entry(left, right)):
            return False
    return True


def _can_list(folder: Path) -> bool:
    try:
        os.listdir(folder)
    except OSError:
        return False
    return True


def _same_unlisted_entry(one: Path, other: Path) -> bool:
    try:
        return same_name(one.name, other.name) and os.path.samestat(os.lstat(one), os.lstat(other))
    except OSError:
        return False


def contained_path(root: Path, path: Path) -> Path | None:
    """The real location of path if that is root or inside it, else None. ``root`` is already resolved.

    Names below root are spelled as on disk, so every command gives one folder one repository key.

    Call this before looking at a path from a request, so an answer never says what exists outside root.
    """
    real = os.path.realpath(path)
    # CodeQL knows the prefix comparison as a containment check. is_relative_to then refuses root-other for root.
    if not real.startswith(str(root)) or not Path(real).is_relative_to(root):
        return None
    return spelled_on_disk(Path(real), root)


SETTINGS_FILE_NAME = "config.toml"
LEGACY_FILE_NAME = "profiles.conf"
BACKUP_DIR_NAME = "backups"
_TOP_LEVEL_KEYS = ("root", "state", "context", "runner-limits", "profiles", "defaults")
_PROFILE_KEYS = ("reviews-per-hour", "repos")
_LIMIT_KEYS = ("memory", "cpus", "pids")
_LEGACY_RECORD = re.compile(r"(?:root|root-json|state|context|runner-limits|profile|repo)(?:\s|$)")
SETTINGS_HEADER = (
    "# Fluffle settings. Fluffle rewrites this file when it saves a change: entries are sorted\n"
    "# and comments are not kept. Every earlier version is kept in the backups folder next to it.\n"
)


def legacy_settings(config_file: Path) -> Path | None:
    """The old-format profiles.conf next to a missing config.toml, which 'fluffle setup' converts."""
    config_file = Path(config_file)
    if config_file.name != SETTINGS_FILE_NAME or config_file.exists() or config_file.is_symlink():
        return None
    legacy = config_file.with_name(LEGACY_FILE_NAME)
    return legacy if legacy.is_file() else None


_POWERSHELL_SINGLE_QUOTES = "'‘’‚‛"


def _escape_powershell_quotes(part: str) -> str:
    return "".join(ch * 2 if ch in _POWERSHELL_SINGLE_QUOTES else ch for ch in part)


def _shell_quote(path: str, *, posix: bool = os.name == "posix") -> str:
    """Quote a path to paste into a shell. Windows names cannot hold a double quote, so wrapping is enough."""
    if posix:
        return shlex.quote(path)
    if any(char in path for char in "$`“”„"):
        # PowerShell expands or ends double quotes at these. Its single quotes are literal; cmd.exe has no such form.
        return "'" + _escape_powershell_quotes(path) + "'"
    return path if re.fullmatch(r"[\w:\\/.~-]+", path) else f'"{path}"'


def settings_command(config_file: Path, command: str) -> str:
    """A command that uses these settings, quoted for a shell. --config is a global option, so it comes first."""
    return f"fluffle --config {_shell_quote(str(config_file))} {command}"


def legacy_message(legacy: Path, config_file: Path, *, default: bool = False) -> str:
    """How to convert old settings. ``default`` means a plain 'fluffle setup' selects this same file."""
    setup = "fluffle setup" if default else settings_command(config_file, "setup")
    return (
        f"Fluffle now keeps settings in {config_file.name}, and {legacy} uses the old format. "
        f"Run `{setup}` to convert it. The old file stays in place for older Fluffle builds."
    )


_BACKSLASH_HINT = (
    "In double quotes a backslash starts an escape such as \\t; "
    "write a Windows path in single quotes, for example 'C:\\code', or with forward slashes"
)


def _looks_legacy(text: str) -> bool:
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line and not line.startswith("#"):
            # An old record is a keyword, a space and a value; 'root = "..."' is TOML.
            return bool(_LEGACY_RECORD.match(line)) and not line.split(None, 1)[-1].startswith("=")
    return False


def load_document(text: str, config_file: Path | None = None) -> dict:
    """Parse settings text as TOML. Old-format text is refused with the way to convert it."""
    text = text.removeprefix("\ufeff")  # Windows PowerShell 5.1 writes this mark in front of UTF-8 text.
    try:
        return tomllib.loads(text)
    except (ValueError, RecursionError) as exc:  # tomllib lets huge numbers and deep nesting escape as these
        if _looks_legacy(text):
            where = f"{config_file} uses" if config_file is not None else "These settings use"
            target = (
                config_file.with_name(SETTINGS_FILE_NAME)
                if config_file is not None and config_file.name == LEGACY_FILE_NAME
                else None
            )
            if target is None:
                hint = (
                    f"Name it {LEGACY_FILE_NAME}, then run `fluffle --config <its folder>/{SETTINGS_FILE_NAME} setup`."
                )
            elif target.exists():
                hint = f"Point --config or FLUFFLE_CONFIG at {target} instead."
            else:
                setup = settings_command(target, "setup")
                hint = f"Convert it with `{setup}`, then point --config or FLUFFLE_CONFIG at {target}."
            raise ConfigError(f"{where} the old profiles.conf format. {hint}") from None
        # Only the line that failed counts: a correct Windows path elsewhere is not the problem.
        # An error without a position is at the end of the document.
        failed = re.search(r"\(at line (\d+), column \d+\)$", str(exc))
        line = text.split("\n")[int(failed[1]) - 1] if failed else text.rstrip().rpartition("\n")[2]
        hint = f". {_BACKSLASH_HINT}" if "\\" in line else ""
        raise ConfigError(f"the settings file is not valid TOML: {exc}{hint}") from None


def _text(value: object, what: str) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{what} must be a non-empty text value in quotes")
    if "\0" in value:
        raise ConfigError(f"{what} must be a valid path")
    return value


def _escape_hint(value: str) -> str:
    """Explain a path that holds control characters, which a double-quoted Windows path turns into."""
    return f". {_BACKSLASH_HINT}" if any(ord(char) < 0x20 for char in value) else ""


def _refuse_escapes(value: str, what: str, *, windows: bool = os.name == "nt") -> None:
    """Windows names cannot hold control characters, so there one is always a mistyped backslash."""
    hint = _escape_hint(value) if windows else ""
    if hint:
        raise ConfigError(f"{what} contains a control character{hint}")


def _limit_token(key: str, value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ConfigError(f'runner-limits: {key} must be a value such as "4g", 2 or 1024, or "none"')
    if len(str(value).split()) != 1:
        raise ConfigError(f"runner-limits: {key} must be one value without spaces; got {value!r}")
    return f"{key}={value}"


def check_document(doc: dict) -> None:
    """Refuse unknown settings and values of the wrong type, naming the setting to fix."""
    for key in doc:
        if key not in _TOP_LEVEL_KEYS:
            raise ConfigError(f"unknown setting '{key}'. Settings are: {', '.join(_TOP_LEVEL_KEYS)}")
    if "root" not in doc:
        raise ConfigError('missing root: add a line such as root = "/path/to/your/code"')
    _text(doc["root"], "root")
    if "state" in doc:
        _refuse_escapes(_text(doc["state"], "state"), "state")
    if "context" in doc and _text(doc["context"], "context").split() != [doc["context"]]:
        raise ConfigError('context must be one Docker context name, for example "colima"')
    limits = doc.get("runner-limits", {})
    if not isinstance(limits, dict):
        raise ConfigError("runner-limits must be a table: [runner-limits]")
    for key in limits:
        if key not in _LIMIT_KEYS:
            raise ConfigError(f"unknown runner limit '{key}'. Limits are: {', '.join(_LIMIT_KEYS)}")
    profiles = doc.get("profiles", {})
    if not isinstance(profiles, dict):
        raise ConfigError("profiles must be tables such as [profiles.team-a]")
    for name, table in profiles.items():
        check_profile_name(name)
        if not isinstance(table, dict):
            raise ConfigError(f"profile '{name}' must be a table: [profiles.{name}]")
        for key in table:
            if key not in _PROFILE_KEYS:
                known = ", ".join(_PROFILE_KEYS)
                raise ConfigError(f"profile '{name}': unknown setting '{key}'. Settings are: {known}")
        limit = table.get("reviews-per-hour")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ConfigError(f"profile '{name}': reviews-per-hour must be a positive whole number")
        repos = table.get("repos", [])
        if not isinstance(repos, list) or not all(isinstance(repo, str) for repo in repos):
            raise ConfigError(f"profile '{name}': repos must be a list of paths in quotes")
        for repo in repos:
            _refuse_escapes(repo, f"profile '{name}': repository {repo!r}")

    defaults = doc.get("defaults", {})
    if not isinstance(defaults, dict):
        raise ConfigError('defaults must contain tables such as [defaults."projects/app"].')
    for rel, table in defaults.items():
        where = f"defaults for '{rel}'"
        try:
            key = safe_repository_key(rel)
        except ConfigError as exc:
            raise ConfigError(f"{where}: {exc}") from None
        if key != rel:
            raise ConfigError(f"{where}: write the path as '{key}', even if repos spells it differently.")
        if not isinstance(table, dict) or not table:
            raise ConfigError(f'{where}: use a nonempty table with a quoted path such as [defaults."projects/app"].')
        for key in table:
            if key not in ("scope", "base", "profiles"):
                raise ConfigError(f"{where}: unknown setting '{key}'. Choose scope, base or profiles.")
        if "scope" in table and table["scope"] not in ("committed", "uncommitted"):
            raise ConfigError(f"{where}: set scope to 'committed' or 'uncommitted'.")
        if "base" in table:
            base = _text(table["base"], f"{where}: base")
            if base.startswith("-") or not base.isprintable() or any(c.isspace() for c in base):
                raise ConfigError(f"{where}: use a base ref without whitespace or a leading dash.")
            if table.get("scope") == "uncommitted":
                raise ConfigError(f"{where}: remove base for uncommitted reviews.")
        if "profiles" in table:
            names = table["profiles"]
            if not isinstance(names, list) or not names or not all(isinstance(n, str) and n in profiles for n in names):
                raise ConfigError(f"{where}: list one or more configured names in profiles.")
            if len(set(names)) != len(names):
                raise ConfigError(f"{where}: list each profile only once.")


def build_config(doc: dict, config_file: Path, source_path: Path | None = None) -> Config:
    """Validate a settings document and resolve its paths against the settings file."""
    check_document(doc)
    limits = doc.get("runner-limits", {})
    runner_limits = (
        parse_runner_limits(" ".join(_limit_token(key, value) for key, value in limits.items()), 0)
        if limits
        else DEFAULT_RUNNER_LIMITS
    )
    profiles: dict[str, Profile] = {}
    repos: dict[str, RepoMapping] = {}
    for name, table in doc.get("profiles", {}).items():
        # macOS and Windows defaults fold case, so 'TeamA' and 'teama' would share one
        # credential folder and one report folder.
        for existing in profiles:
            if existing.casefold() == name.casefold():
                raise ConfigError(
                    f"profile '{name}' differs from '{existing}' only by case; rename one of them in the settings file"
                )
        profiles[name] = Profile(name=name, limit=table["reviews-per-hour"])
        for raw in table.get("repos", []):
            rel = safe_repository_key(raw)
            if rel in repos and repos[rel].profile == name:
                raise ConfigError(f"repository '{rel}' is listed twice under '{name}'; keep one")
            if rel in repos:
                raise ConfigError(
                    f"repository '{rel}' is listed under both '{repos[rel].profile}' and '{name}'; keep one"
                )
            repos[rel] = RepoMapping(path=rel, profile=name)

    for rel, table in doc.get("defaults", {}).items():
        if rel not in repos:
            raise ConfigError(f"defaults for '{rel}': map this repository under a profile or remove its defaults.")
        repos[rel] = replace(
            repos[rel],
            scope=table.get("scope"),
            base=table.get("base"),
            request_profiles=tuple(table.get("profiles", ())),
        )

    root_raw = doc["root"]
    try:
        root = Path(root_raw).expanduser()
        if not root.is_absolute():
            root = config_file.parent / root
        root = root.resolve()
        root_mode = root.stat().st_mode
    except FileNotFoundError:
        selected = source_path or config_file
        legacy = selected if selected.name == LEGACY_FILE_NAME else legacy_settings(config_file)
        if legacy is not None:  # 'fluffle setup' converts it, so 'root set' has no settings to change yet
            advice = f"change root in {legacy} and run setup again"
        else:
            advice = f"run `{settings_command(config_file, 'root set FOLDER')}` to choose another folder"
        raise ConfigError(
            f"root directory does not exist: {root}{_escape_hint(root_raw)}. Create it, or {advice}."
        ) from None
    except OSError as exc:
        hint = _escape_hint(root_raw)
        if hint:  # Windows refuses such a name as invalid instead of reporting a missing folder.
            raise ConfigError(f"root is not a usable directory: {exc}{hint}") from None
        raise ConfigError(
            f"root is not accessible: {exc}. Check that this user can read that directory, "
            "or point root in the settings file at a directory this user can read."
        ) from None
    except (RuntimeError, ValueError) as exc:
        raise ConfigError(f"root is not a usable directory: {exc}") from None
    if not stat.S_ISDIR(root_mode):
        raise ConfigError(f"root is not a directory: {root}. Point root in the settings file at a directory.")

    state_dir: Path | None = None
    if "state" in doc:
        try:
            state_dir = Path(doc["state"]).expanduser()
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
        docker_context=doc.get("context"),
        source_path=source_path,
        runner_limits=runner_limits,
    )


def _locate(path: Path) -> tuple[Path, Path]:
    try:
        source_path = Path(path).expanduser().absolute()
        return source_path, resolve_path(source_path)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError(f"cannot resolve settings path {path}: {exc}") from None


def parse_config(path: Path, *, text: str | None = None) -> Config:
    """Read and validate a settings file (TOML). See config.example.toml for the format."""
    source_path, config_file = _locate(path)
    if text is None:
        legacy = legacy_settings(source_path)
        if legacy is not None:
            raise ConfigError(legacy_message(legacy, source_path))
        try:
            text = config_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"cannot read {config_file}: {exc}") from None
    # Advice names the path the person selected; relative folders still resolve from the real file.
    return build_config(load_document(text, source_path), config_file, source_path)


def _toml_string(value: str) -> str:
    out = ['"']
    for char in value:
        code = ord(char)
        if 0xD800 <= code <= 0xDFFF:
            raise ConfigError(f"this value cannot be stored in the settings file: {value!r}")
        if char in '"\\':
            out.append("\\" + char)
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\u{code:04x}")
        else:
            out.append(char)
    out.append('"')
    return "".join(out)


def _toml_value(value: object) -> str:
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return repr(value)
    raise ConfigError(f"this value cannot be stored in the settings file: {value!r}")


def render_settings(doc: dict) -> str:
    """Write a checked settings document as TOML in a fixed order: settings, limits, then profiles A to Z."""
    check_document(doc)
    lines = [SETTINGS_HEADER]
    for key in ("root", "state", "context"):
        if key in doc:
            lines.append(f"{key} = {_toml_value(doc[key])}\n")
    limits = doc.get("runner-limits", {})
    if limits:
        lines.append("\n[runner-limits]\n")
        for key in _LIMIT_KEYS:
            if key in limits:
                lines.append(f"{key} = {_toml_value(limits[key])}\n")
    profiles = doc.get("profiles", {})
    for name in sorted(profiles, key=lambda item: (item.casefold(), item)):
        table = profiles[name]
        repos = sorted(table.get("repos", []), key=lambda item: (item.casefold(), item))
        lines.append(f"\n[profiles.{name}]\n")
        lines.append(f"reviews-per-hour = {_toml_value(table['reviews-per-hour'])}\n")
        if repos:
            lines.append("repos = [\n" + "".join(f"  {_toml_string(repo)},\n" for repo in repos) + "]\n")
        else:
            lines.append("repos = []\n")
    for rel, table in sorted(doc.get("defaults", {}).items()):
        lines.append(f"\n[defaults.{_toml_string(rel)}]\n")
        for key in ("scope", "base"):
            if key in table:
                lines.append(f"{key} = {_toml_string(table[key])}\n")
        if "profiles" in table:
            names = ", ".join(_toml_string(name) for name in table["profiles"])
            lines.append(f"profiles = [{names}]\n")
    return "".join(lines)


def legacy_document(text: str) -> dict:
    """Read old-format profiles.conf text into a settings document, with line numbers on errors.

    Format (one record per line, '#' starts a comment):

        root <absolute-or-config-relative directory>
        profile <name> <reviews-per-hour>
        repo <path-relative-to-root> <profile-name>
        runner-limits [memory=<size>] [cpus=<number>] [pids=<count>]
    """
    doc: dict = {}
    profiles: dict[str, dict] = {}
    repo_rows: list[tuple[int, str, str]] = []
    for lineno, raw_line in enumerate(text.removeprefix("\ufeff").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        kind = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""

        if kind in {"root", "root-json"}:
            if "root" in doc:
                raise ConfigError(f"line {lineno}: root is declared more than once")
            if not rest:
                raise ConfigError(f"line {lineno}: root needs a directory")
            root_raw: object = rest
            if kind == "root-json":
                try:
                    root_raw = json.loads(rest)
                except (ValueError, RecursionError):
                    raise ConfigError(f"line {lineno}: root must be a valid path") from None
                if not isinstance(root_raw, str):
                    raise ConfigError(f"line {lineno}: root must be a valid path")
                if not root_raw:
                    raise ConfigError(f"line {lineno}: root needs a directory")
            if "\0" in root_raw:
                raise ConfigError(f"line {lineno}: root must be a valid path")
            doc["root"] = root_raw
        elif kind == "state":
            if "state" in doc:
                raise ConfigError(f"line {lineno}: state is declared more than once")
            if not rest:
                raise ConfigError(f"line {lineno}: state needs a directory")
            doc["state"] = rest
        elif kind == "context":
            if "context" in doc:
                raise ConfigError(f"line {lineno}: context is declared more than once")
            if not rest or len(rest.split()) != 1:
                raise ConfigError(f"line {lineno}: expected 'context <docker-context-name>'")
            doc["context"] = rest
        elif kind == "runner-limits":
            if "runner-limits" in doc:
                raise ConfigError(
                    f"line {lineno}: runner-limits is declared more than once; put every limit on one line"
                )
            parse_runner_limits(rest, lineno)
            doc["runner-limits"] = dict(token.partition("=")[::2] for token in rest.split())
        elif kind == "profile":
            tokens = rest.split()
            if len(tokens) != 2:
                raise ConfigError(f"line {lineno}: expected 'profile <name> <reviews-per-hour>'")
            name, limit_text = tokens
            check_profile_name(name, lineno)
            if name in profiles:
                raise ConfigError(f"line {lineno}: duplicate profile '{name}'")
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
            profiles[name] = {"reviews-per-hour": limit, "repos": []}
        elif kind == "repo":
            tokens = rest.rsplit(None, 1)
            if len(tokens) != 2:
                raise ConfigError(f"line {lineno}: expected 'repo <path> <profile>'")
            check_profile_name(tokens[1], lineno)
            repo_rows.append((lineno, tokens[0], tokens[1]))
        else:
            raise ConfigError(f"line {lineno}: unknown record '{kind}'")

    if "root" not in doc:
        raise ConfigError("missing 'root <directory>' record")
    seen: set[str] = set()
    for lineno, raw_path, profile_name in repo_rows:
        rel = safe_repository_key(raw_path, lineno)
        if profile_name not in profiles:
            raise ConfigError(f"line {lineno}: repo maps to undefined profile '{profile_name}'")
        if rel in seen:
            raise ConfigError(f"line {lineno}: duplicate repository mapping '{rel}'")
        seen.add(rel)
        profiles[profile_name]["repos"].append(rel)
    if profiles:
        doc["profiles"] = profiles
    return doc


def parse_legacy_config(path: Path, *, text: str | None = None) -> Config:
    """Read and validate an old-format profiles.conf. Used only to convert it to config.toml."""
    source_path, config_file = _locate(path)
    if text is None:
        try:
            text = config_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"cannot read {config_file}: {exc}") from None
    return build_config(legacy_document(text), config_file, source_path)

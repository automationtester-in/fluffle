"""Command-line interface for Fluffle."""

# PYTHON_ARGCOMPLETE_OK

from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import json
import os
import subprocess
import sys
import tempfile
import time
import webbrowser
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from datetime import datetime, tzinfo
from pathlib import Path
from threading import Event, Thread
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from argcomplete import autocomplete, shellcode
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Confirm
from rich.table import Table
from rich.text import Text

from fluffle import (
    __version__,
    archive,
    batch,
    dashboard,
    docker,
    grouped,
    hosted,
    onboard,
    policy,
    retention,
    review,
    setup,
    worker,
    worker_client,
)
from fluffle.config import (
    BACKUP_DIR_NAME,
    LEGACY_FILE_NAME,
    SETTINGS_FILE_NAME,
    Config,
    ConfigError,
    _shell_quote,
    legacy_document,
    legacy_message,
    legacy_settings,
    parse_config,
    parse_legacy_config,
    resolve_path,
    settings_command,
    spelled_on_disk,
)
from fluffle.request_store import RequestStore
from fluffle.state import (
    DASHBOARD_REQUEST_ID_ENV,
    REQUEST_ID_RE,
    State,
    ensure_private_dir,
    process_started,
    restrict,
    utc_iso,
)
from fluffle.worker_ssh import SSHWorker

NEW_PROFILE_LIMIT = 3  # hourly target of a new profile when --limit is not given
EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_NOT_LOGGED_IN = 78  # same as the container entrypoint
EXIT_INTERRUPTED = 130
EXIT_QUOTA = review.EXIT_QUOTA  # a profile has no free slot right now

console = Console()


COMPLETION_SHELLS = ("bash", "zsh", "fish", "powershell")
UPSTREAM_INFO_FLAGS = frozenset({"-h", "--help", "-v", "--version"})
API_KEY_FILE_HELP = (
    f"read a CodeRabbit API key from PATH, or from standard input with '-' (default: ${review.API_KEY_ENV} if set, "
    "else the profile's saved sign-in)"
)


class _FullNameParser(argparse.ArgumentParser):
    """Long options must be spelled in full, so argparse and the login splitter agree on every option."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)


def build_parser() -> argparse.ArgumentParser:
    parser = _FullNameParser(
        prog="fluffle",
        description="Run CodeRabbit CLI reviews in disposable Docker containers and track results locally.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  fluffle add ~/code/app
  fluffle review ~/code/app --dry-run --uncommitted
  fluffle dash --serve --open
  fluffle runs --last 5

Run fluffle COMMAND --help for options and examples.
Put global options before the command. Use fluffle completion --help to enable tab completion.""",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--config",
        type=Path,
        help="settings file ($FLUFFLE_CONFIG, then ~/.fluffle/config.toml)",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        help="state directory ($FLUFFLE_STATE_DIR, config state record, then ~/.fluffle/state)",
    )
    parser.add_argument(
        "--docker-context",
        help="Docker context ($FLUFFLE_DOCKER_CONTEXT, config context record, then the active context)",
    )
    # Set only by a dashboard that started with no Docker context; its workers refuse a context record added later.
    parser.add_argument("--started-without-context", action="store_true", help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="command", required=False, metavar="COMMAND", parser_class=_FullNameParser)

    p = sub.add_parser(
        "add",
        help="onboard a repository; your GitHub account picks the profile",
        description="Onboard a repository. Without --profile, a repository owned by a GitHub account that gh is "
        "signed in to (or one of its organizations) is mapped to a profile named after that owner. Pass "
        "--profile NAME to choose an existing or new CodeRabbit profile yourself. If the repository is already "
        "mapped to another profile, Fluffle asks before moving it.",
    )
    p.add_argument("repo", help="repository folder (absolute, or relative to the current folder or the root)")
    p.add_argument(
        "--profile",
        help="existing or new profile for this repository (default: the repository's GitHub owner, "
        "when gh is signed in to that account or one of its organizations)",
    )
    p.add_argument(
        "--limit", type=int, default=NEW_PROFILE_LIMIT, help="hourly target for a new profile (default: %(default)s)"
    )
    p.add_argument(
        "-y", "--yes", action="store_true", help="do not ask questions (never moves a repository to another profile)"
    )

    p = sub.add_parser(
        "map",
        help="map a repository to an existing profile, or move it to another one",
        description="Set the profile that reviews a repository by default. A repository that is already mapped moves "
        "to the named profile.",
    )
    p.add_argument("repo", metavar="REPO", help="repository folder (absolute, or relative to here or the root)")
    p.add_argument("profile", metavar="PROFILE", help="existing profile name")

    p = sub.add_parser(
        "unmap",
        help="remove a repository's mapping",
        description="Remove a repository's mapping from the settings. The checkout, its reports, and the profile "
        "stay. This also works after the checkout was deleted.",
    )
    p.add_argument("repo", metavar="REPO", help="mapped repository (absolute, or relative to here or the root)")

    profiles = sub.add_parser("profile", help="add a profile or change its hourly target")
    profile_sub = profiles.add_subparsers(dest="profile_action", required=True, metavar="add|set-limit")
    p = profile_sub.add_parser("add", help="add a profile without mapping a repository to it")
    p.add_argument("profile", metavar="NAME", help="new profile name")
    p.add_argument("--limit", type=int, default=NEW_PROFILE_LIMIT, help="hourly target (default: %(default)s)")
    p = profile_sub.add_parser("set-limit", help="change a profile's hourly target")
    p.add_argument("profile", metavar="NAME", help="existing profile name")
    p.add_argument("limit", type=int, metavar="N", help="reviews per hour; use the account's CodeRabbit plan limit")

    root = sub.add_parser("root", help="change the folder that holds your repositories")
    root_sub = root.add_subparsers(dest="root_action", required=True, metavar="set")
    p = root_sub.add_parser(
        "set",
        help="point the settings at another root folder",
        description="Change root in the settings. Mappings keep their paths relative to root, so every mapped "
        "repository must already be at the same place under the new folder; otherwise nothing changes.",
    )
    p.add_argument("path", type=Path, metavar="FOLDER", help="existing folder (absolute, or relative to here)")

    p = sub.add_parser("stop", help="stop a review in progress")
    p.add_argument("request_id", metavar="ID", help="request ID shown by fluffle runs or the dashboard")

    p = sub.add_parser("logs", help="show a review's output (running or finished)")
    p.add_argument("request_id", metavar="ID", help="request ID shown by fluffle runs or the dashboard")

    requests = sub.add_parser("request", help="manage grouped reviews against one frozen repository snapshot")
    request_sub = requests.add_subparsers(
        dest="request_action", required=True, metavar="start|show|add|retry|stop|list"
    )
    p = request_sub.add_parser("start", help="freeze a repository and start reviews for profiles")
    p.add_argument("repo", metavar="REPO")
    p.add_argument(
        "--base",
        metavar="REF",
        help="branch, tag or commit to compare HEAD with (required unless configured or --uncommitted, which "
        "compares with HEAD and ignores this)",
    )
    p.add_argument(
        "--profile",
        action="append",
        metavar="NAME",
        help="repeat it for several profiles, replacing this repository's request profiles",
    )
    p.add_argument("--uncommitted", action="store_true", help="review only uncommitted tracked changes")
    p.add_argument("--include-untracked", action="store_true", help="include untracked files with --uncommitted")
    p.add_argument("--wait", action="store_true", help="wait for each profile's next available slot")
    p.add_argument(
        "--detach",
        action="store_true",
        help="return once a background worker has the reviews; follow them with 'fluffle request show ID'",
    )
    p.add_argument("--record-github-account", action="store_true", help="save the active gh login with the request")
    for action, help_text in (
        ("show", "show a grouped request"),
        ("add", "add a profile run"),
        ("retry", "retry a run"),
        ("stop", "stop grouped runs"),
        ("list", "list grouped requests"),
    ):
        p = request_sub.add_parser(action, help=help_text)
        if action != "list":
            p.add_argument("request_id", metavar="ID")
        if action == "add":
            p.add_argument(
                "--provider",
                choices=("coderabbit", "pr-agent"),
                default="coderabbit",
                help="reviewer for this attempt (PR-Agent requires --profile local)",
            )
            p.add_argument(
                "--profile",
                required=True,
                metavar="NAME",
                help="configured profile that reviews the saved change, or `local` for PR-Agent",
            )
        elif action == "retry":
            p.add_argument("run_id", metavar="RUN_ID")
        elif action == "stop":
            p.add_argument("run_id", nargs="?", metavar="RUN_ID")
        if action in {"add", "retry"}:
            p.add_argument("--wait", action="store_true", help="wait for an available slot")
        elif action in {"show", "list"}:
            p.add_argument("--json", action="store_true", help="write JSON instead of a table")

    worker = request_sub.add_parser("_execute")
    worker.add_argument("request_id")
    worker.add_argument("run_ids", nargs="+")
    worker.add_argument("--wait", action="store_true")
    worker.add_argument("--await-launch", action="store_true", help=argparse.SUPPRESS)

    p = sub.add_parser(
        "hosted",
        help="show what review apps posted on a GitHub pull request",
        description="Show the latest review of each app, such as CodeRabbit's, on a GitHub pull request, and whether "
        "it was posted on the newest commit. Reads GitHub through gh. It never starts a review and uses no quota.",
    )
    p.add_argument("repo", metavar="REPO", help="repository folder (absolute, or relative to here or the root)")
    p.add_argument("number", type=int, metavar="PR", help="pull request number")
    p.add_argument("--json", action="store_true", help="write JSON with each comment's file and link")

    p.add_argument("--save-to", metavar="ID", help="replace the local app review snapshot of a matching request")

    p = sub.add_parser(
        "greptile",
        help="preview or post a Greptile review request on GitHub",
        description="Preview a GitHub comment asking Greptile to review an open PR. Posting may use Greptile credits.",
    )
    p.add_argument("slug", metavar="OWNER/REPO", help="GitHub repository with Greptile enabled")
    p.add_argument("number", type=int, metavar="PR", help="pull request number")
    p.add_argument("--post", action="store_true", help="post @greptileai as the active gh account")

    archive_parser = sub.add_parser("archive", help="back up and restore private review artifacts")
    archive_sub = archive_parser.add_subparsers(dest="archive_action", required=True)
    p = archive_sub.add_parser("export", help="write a new checksummed archive")
    p.add_argument("path", type=Path, metavar="ARCHIVE")
    p.add_argument("--include-requests", action="store_true", help="include saved Git history and patches")
    p.add_argument("--recipient-file", type=Path, help="encrypt with the public age recipients in this file")
    p = archive_sub.add_parser("verify", help="verify archived files against the manifest")
    p.add_argument("path", type=Path, metavar="ARCHIVE")
    p.add_argument("--identity-file", type=Path, help="decrypt with this age identity file")
    p = archive_sub.add_parser("show", help="read a saved report, retained log, or evidence directly from an archive")
    p.add_argument("path", type=Path, metavar="ARCHIVE")
    p.add_argument("run_id", metavar="RUN_ID")
    p.add_argument("--artifact", choices=("report", "log", "evidence"), default="report")
    p.add_argument("--identity-file", type=Path, help="decrypt with this age identity file")
    p = archive_sub.add_parser("restore", help="recreate a saved review input in a new checkout")
    p.add_argument("path", type=Path, metavar="ARCHIVE")
    p.add_argument("request_id", metavar="REQUEST_ID")
    p.add_argument("destination", type=Path)
    p.add_argument("--identity-file", type=Path, help="decrypt with this age identity file")

    p = sub.add_parser(
        "prune",
        help="delete old reports, logs, saved inputs and Docker leftovers; history stays",
        description="Delete review artifacts older than a cutoff: reports, evidence, retained logs, launch logs, "
        "saved request inputs, cached Git packs, pinned Docker targets and create-fence containers. "
        "Run history and request records stay, and Fluffle shows what was pruned. Nothing that belongs to a "
        "queued or running review, or to a request with unfinished attempts, is touched.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  fluffle prune --dry-run
  fluffle prune --older-than 2w
  fluffle prune --archive /path/to/reviews.tar.age --identity-file /path/to/identity.txt
  fluffle prune --remove-fences    # only after the Docker daemon has restarted

With --archive, a saved input is deleted only when the verified archive holds it with
matching checksums. Without --archive, saved inputs past the cutoff are deleted.""",
    )
    p.add_argument(
        "--older-than",
        default=retention.DEFAULT_OLDER_THAN,
        metavar="AGE",
        help="age such as 12h, 30d or 2w (default: %(default)s)",
    )
    p.add_argument("--dry-run", action="store_true", help="show what would be removed and remove nothing")
    p.add_argument("--archive", type=Path, metavar="ARCHIVE", help="keep saved inputs this verified archive lacks")
    p.add_argument("--identity-file", type=Path, help="decrypt an encrypted --archive with this age identity file")
    p.add_argument(
        "--remove-fences",
        action="store_true",
        help="also remove old create-fence containers; confirms the Docker daemon restarted since, "
        "or that no old container create can still arrive",
    )

    workers = sub.add_parser("worker", help="run frozen reviews on an enrolled OpenSSH worker")
    worker_sub = workers.add_subparsers(dest="worker_action", required=True)
    p = worker_sub.add_parser("prepare", help="freeze input and allocate a run ID without starting a review")
    p.add_argument("repo", metavar="REPO")
    p.add_argument("--base", metavar="REF")
    p.add_argument("--uncommitted", action="store_true")
    p.add_argument("--include-untracked", action="store_true")
    p.add_argument("--record-github-account", action="store_true", help="save the active gh login with the request")
    for action in ("submit", "status", "stop", "fetch"):
        p = worker_sub.add_parser(action, help=f"{action} a remote review")
        p.add_argument("run_id", metavar="RUN_ID", nargs="?" if action == "submit" else None)
        p.add_argument("--host", required=True)
        p.add_argument("--user", required=True)
        p.add_argument("--port", type=int, default=22)
        p.add_argument("--identity-file", type=Path, required=True)
        p.add_argument("--known-hosts-file", type=Path, required=True)
        p.add_argument("--worker-id", required=True)
        if action == "submit":
            p.add_argument("--request-id", required=True)
            p.add_argument("--profile", required=True)
            p.add_argument("--send-history", required=True, action="store_true", help="allow Git history transfer")
    p = worker_sub.add_parser("login", help="provision a profile on the worker machine")
    p.add_argument("profile")
    p.add_argument("--image", required=True, help="prebuilt runner image ID")
    for action in ("serve", "_run"):
        p = worker_sub.add_parser(action)
        p.add_argument("--worker-id", required=True)
        p.add_argument("--allow-profile", action="append", required=True)
        p.add_argument("--image", required=True, help="prebuilt runner image ID")
        p.add_argument(
            "--checkout-root", type=Path, required=True, help="private checkout directory on a separate filesystem"
        )
        if action == "_run":
            p.add_argument("run_id")

    p = sub.add_parser("login", help="sign a profile in to CodeRabbit (interactive)")
    p.add_argument("--relogin", action="store_true", help="sign out of the saved session before signing in again")
    p.add_argument("profile", help="profile name from the settings file")
    p.add_argument("login_args", nargs=argparse.REMAINDER, help="extra flags for 'coderabbit auth login'")

    p = sub.add_parser("status", help="show whether profiles are signed in")
    p.add_argument("profile", nargs="?", help="profile to check (default: all profiles)")
    p.add_argument(
        "--show-account",
        action="store_true",
        help="also print the account identity (may be an email address)",
    )

    p = sub.add_parser("usage", help="show CodeRabbit's review allowance for a profile")
    p.add_argument("profile", help="profile name from the settings file")
    p.add_argument("--agent", action="store_true", help="write CodeRabbit's machine-readable usage output")

    p = sub.add_parser(
        "upstream",
        help="run a CodeRabbit command and stream its response",
        usage="fluffle upstream [--repo REPO] [--write-repo] [--persist-home] PROFILE -- COMMAND [ARG ...]",
    )
    p.add_argument("--repo", help="mount a repository under the configured root as /repo")
    p.add_argument("--write-repo", action="store_true", help="allow writes to the mounted repository")
    p.add_argument("--persist-home", action="store_true", help="save changes in this profile's private CodeRabbit home")
    p.add_argument("profile", help="profile name from the settings file")
    p.add_argument(
        "upstream_args", nargs=argparse.REMAINDER, metavar="COMMAND", help="CodeRabbit command and arguments"
    )

    p = sub.add_parser("list", help="show profiles, sign-in state, hourly use, and repositories")
    p.add_argument("--no-auth-check", action="store_true", help="skip the (slower) sign-in check")
    p.add_argument("--json", action="store_true", help="write JSON instead of a table")

    p = sub.add_parser("history", aliases=["runs"], help="show the run index")
    p.add_argument("-n", "--last", type=int, help="only the newest N runs")
    p.add_argument("--wide", action="store_true", help="also show the branch")
    p.add_argument("--json", action="store_true", help="write JSON instead of a table")

    p = sub.add_parser(
        "review",
        help="review one repository (options for the review go after the repo path)",
        description="Run one CodeRabbit review with the repository's mapped profile or an explicit override.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  fluffle review ~/code/app --uncommitted
  fluffle review ~/code/app --dry-run --base main --dir src
  fluffle review --profile team-a --wait ~/code/app --uncommitted

Fluffle options work on either side of REPO. Put a literal -- before any
options that must go directly to CodeRabbit.""",
    )
    p.add_argument("--profile", help="use this profile for this run only (the mapping is unchanged)")
    p.add_argument("--wait", action="store_true", help="wait for a slot under the local hourly target")
    p.add_argument(
        "--preflight",
        action="store_true",
        help="refuse to start when the repository has no commits (default: run and record any failure)",
    )
    p.add_argument("--dry-run", action="store_true", help="print the container command and exit")
    p.add_argument("--api-key-file", metavar="PATH", help=API_KEY_FILE_HELP)
    p.add_argument(
        "--max-files",
        type=int,
        default=review.DEFAULT_MAX_FILES,
        help="warn when the scope has more files than this (default: %(default)s)",
    )
    p.add_argument("repo", metavar="REPO", help="repository folder (absolute or relative to the configured root)")
    p.add_argument("review_args", nargs=argparse.REMAINDER, help="flags passed to 'coderabbit review'")

    p = sub.add_parser("batch", help="run many reviews at once; one job per line in the jobs file")
    p.add_argument("jobs_file", type=Path, metavar="FILE", help="one repository and its review options per line")
    p.add_argument("--jobs", type=int, default=4, help="most reviews to launch at once (default: %(default)s)")
    p.add_argument(
        "--wait",
        action="store_true",
        help="wait for slots under the local hourly target (default: send reviews without waiting)",
    )
    p.add_argument("--api-key-file", metavar="PATH", help=API_KEY_FILE_HELP)

    p = sub.add_parser("dashboard", aliases=["dash"], help="build or serve the local review dashboard")
    p.add_argument("--serve", action="store_true", help="serve on 127.0.0.1 with live refresh")
    p.add_argument("--port", type=int, default=8765, help="local server port (default: %(default)s)")
    p.add_argument("--open", action="store_true", help="open the page in a browser")
    p.add_argument("--tz", help="IANA time zone for display, e.g. Asia/Kolkata (default: this computer's zone)")

    sub.add_parser("coderabbit-version", help="print the CodeRabbit CLI version in the runner image")
    sub.add_parser("doctor", help="check Python, Docker, configuration, and permissions")
    setup_parser = sub.add_parser(
        "setup", help="prepare this machine: settings folder, Git, Docker runtime, and the runner image"
    )
    setup_parser.add_argument("-y", "--yes", action="store_true", help="run suggested install and start commands")
    setup_parser.add_argument("--check", action="store_true", help="report what is missing without changing anything")
    sub.add_parser("check-config", aliases=["check"], help="validate the settings file and print its mappings")
    p = sub.add_parser(
        "completion",
        help="print a shell script that enables tab completion",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Load the generated script in your shell:
  Bash         eval "$(fluffle completion bash)"
  Zsh          autoload -Uz compinit && compinit
               eval "$(fluffle completion zsh)"
  Fish         fluffle completion fish | source
  PowerShell   fluffle completion powershell | Out-String | Invoke-Expression""",
    )
    p.add_argument("shell", choices=COMPLETION_SHELLS, help="shell to generate the script for")
    return parser


def split_review_args(args: argparse.Namespace) -> None:
    """Take runner-owned flags out of the pass-through list, wherever they appear.

    argparse hands everything after the repository path to CodeRabbit, so ``review REPO --dry-run``
    would otherwise start a real review with ``--dry-run`` inside it. Runner flags are pulled out
    here. A literal ``--`` ends the runner's options; everything after it goes to CodeRabbit as-is.
    """
    tokens = list(args.review_args)
    remaining: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            remaining.extend(tokens[i:])
            break
        # An --api-key stays here so cmd_review refuses it, after `--` too.
        if tok == "--preflight":
            args.preflight = True
        elif tok == "--wait":
            args.wait = True
        elif tok == "--dry-run":
            args.dry_run = True
        elif tok in ("--profile", "--max-files", "--api-key-file"):
            if i + 1 >= len(tokens):
                raise ConfigError(f"{tok} needs a value")
            value = tokens[i + 1]
            i += 1
            if tok == "--profile":
                args.profile = value
            elif tok == "--api-key-file":
                args.api_key_file = value
            else:
                try:
                    args.max_files = int(value)
                except ValueError:
                    raise ConfigError("--max-files needs a whole number") from None
        elif tok.startswith(("--profile=", "--max-files=", "--api-key-file=")):
            key, _, value = tok.partition("=")
            if key == "--profile":
                args.profile = value
            elif key == "--api-key-file":
                args.api_key_file = value
            else:
                try:
                    args.max_files = int(value)
                except ValueError:
                    raise ConfigError("--max-files needs a whole number") from None
        else:
            remaining.append(tok)
        i += 1
    args.review_args = remaining


def _resolve_tz(name: str | None) -> tzinfo:
    if not name:
        return datetime.now().astimezone().tzinfo or ZoneInfo("UTC")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f"unknown time zone '{name}' (use an IANA name such as UTC or Asia/Kolkata)") from None


def _load(args: argparse.Namespace) -> tuple[Config, State]:
    config_path = _config_path(args)
    args.settings_loaded = config_path.is_file()
    if args.settings_loaded:
        config = parse_config(config_path)
    elif args.command == "dashboard" and args.serve and not config_path.exists():
        config = Config(config_path.resolve(), Path.cwd(), {}, {}, source_path=config_path.absolute())
    else:
        raise ConfigError(_no_settings_message(args, config_path))
    state_dir = (
        args.state_dir
        or (Path(os.environ["FLUFFLE_STATE_DIR"]) if os.environ.get("FLUFFLE_STATE_DIR") else None)
        or config.state_dir
        or user_state_dir()
    )
    return config, State(Path(state_dir).expanduser().resolve())


def _no_settings_message(args: argparse.Namespace, config_path: Path) -> str:
    add = settings_command(config_path, "add <repo>") if args.config is not None else "fluffle add <repo>"
    return f"no settings yet at {config_path}. Onboard a repository first: {add}"


def user_state_dir(platform: str = os.name, env: Mapping[str, str] = os.environ) -> Path:
    """Where reviews, reports and the quota ledger live when the settings name no 'state' folder."""
    return user_config_dir(platform, env) / "state"


def _docker_context(args: argparse.Namespace) -> str | None:
    return args.docker_context or os.environ.get("FLUFFLE_DOCKER_CONTEXT") or None


def _source_dir() -> Path:
    """The folder the image is built from: the Dockerfile and entrypoint shipped inside this package."""
    if os.environ.get("FLUFFLE_SOURCE"):
        return Path(os.environ["FLUFFLE_SOURCE"]).expanduser().resolve()
    return Path(__file__).resolve().parent / "image"


def _selected_profiles(config: Config, name: str | None) -> list[str]:
    if name:
        config.profile(name)
        return [name]
    return list(config.profiles)


def _logged_in(context: str | None, state: State, profile: str) -> tuple[bool, str | None]:
    state.ensure_profile(profile)
    return docker.probe_status(context, docker.IMAGE_TAG, state.auth_home(profile))


def reject_api_key_args(args: list[str]) -> None:
    """Refuse a CodeRabbit API key typed into `login` or `upstream` arguments.

    Those arguments go to the host `docker` command line, where `ps` and `docker inspect` show them.
    """
    if any(arg == "--api-key" or arg.startswith("--api-key=") for arg in args):
        raise ConfigError(
            "Do not pass --api-key here: the key would appear on the docker command line, where other local "
            "users can read it. Give reviews a key with `fluffle review REPO --api-key-file PATH` (or `-` for "
            f"standard input) or the {review.API_KEY_ENV} environment variable, or sign in with `fluffle login "
            "PROFILE` in a browser. No container was started."
        )


def cmd_login(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    reject_api_key_args(args.login_args)
    config.profile(args.profile)
    state.ensure_profile(args.profile)
    docker.build_image(context, docker.IMAGE_TAG, _source_dir())
    ok, _ = docker.probe_status(context, docker.IMAGE_TAG, state.auth_home(args.profile))
    if getattr(args, "relogin", False) and ok:
        print(f"Signing out the saved CodeRabbit session for profile '{args.profile}'.")
        logout = docker.upstream_command(
            context=context,
            image=docker.IMAGE_TAG,
            auth_home=state.auth_home(args.profile),
            repo=None,
            write_repo=False,
            writable_home=True,
            upstream_args=["auth", "logout"],
            common_dir=None,
            limits=config.runner_limits,
        )
        if docker.run_container(logout) != 0:
            print(f"Could not complete sign-out for profile '{args.profile}'; stopping before a new login.")
            return EXIT_NOT_LOGGED_IN
        ok, _ = docker.probe_status(context, docker.IMAGE_TAG, state.auth_home(args.profile))
        if ok:
            print(f"Could not clear the saved session for profile '{args.profile}'.")
            return EXIT_NOT_LOGGED_IN
    if ok:
        print(f"Profile '{args.profile}' is already signed in; reusing the saved credentials.")
        return EXIT_OK
    extra = args.login_args
    print(f"Starting CodeRabbit sign-in for profile '{args.profile}'. Complete the browser flow.")
    cmd = docker.login_command(
        context, docker.IMAGE_TAG, state.auth_home(args.profile), extra, limits=config.runner_limits
    )
    rc = docker.run_container(cmd)
    ok, _ = docker.probe_status(context, docker.IMAGE_TAG, state.auth_home(args.profile))
    print(f"Profile '{args.profile}': {'signed in' if ok else 'NOT signed in'}.")
    return EXIT_OK if ok and rc == 0 else EXIT_NOT_LOGGED_IN


def cmd_status(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    docker.build_image(context, docker.IMAGE_TAG, _source_dir())
    for name in _selected_profiles(config, args.profile):
        ok, account = _logged_in(context, state, name)
        if not ok:
            console.print(Text.assemble(("✗ ", "red"), (name, "bold"), " not signed in"))
        elif args.show_account and account:
            console.print(Text.assemble(("✓ ", "green"), (name, "bold"), f" signed in ({account})"))
        else:
            console.print(Text.assemble(("✓ ", "green"), (name, "bold"), " signed in"))
    return EXIT_OK


def cmd_usage(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    config.profile(args.profile)
    state.ensure_profile(args.profile)
    docker.build_image(context, docker.IMAGE_TAG, _source_dir())
    command = docker.usage_command(
        context, docker.IMAGE_TAG, state.auth_home(args.profile), agent=args.agent, limits=config.runner_limits
    )
    return docker.run_container(command)


def cmd_upstream(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    upstream_args = review.strip_separator(args.upstream_args)
    if not upstream_args:
        raise ConfigError("Pass a CodeRabbit command after --. Run fluffle upstream --help for usage.")
    name = upstream_args[0]
    if name == "review":
        raise ConfigError("Use fluffle review REPO -- [CodeRabbit arguments] so the review uses the profile quota.")
    if name == "update":
        raise ConfigError("Update the runner's CodeRabbit version pin and rebuild the image. See docs/CODERABBIT.md.")
    if name not in docker.UPSTREAM_COMMANDS and not (name in UPSTREAM_INFO_FLAGS and len(upstream_args) == 1):
        raise ConfigError("Pass an explicit CodeRabbit command. Run fluffle upstream PROFILE -- help to list commands.")
    if args.write_repo and args.repo is None:
        raise ConfigError("--write-repo requires --repo REPO.")
    config.profile(args.profile)
    reject_api_key_args(upstream_args)
    repo = _resolve_repo(config, args.repo) if args.repo is not None else None
    if repo is not None:
        review.reject_state_inside_checkout(state, repo)
    # Decide the metadata mount once, before the image build, so a change during the build cannot silently drop it.
    admission = None
    if repo is not None:
        admission = review.admit_metadata(repo, config.root)
        if not admission.usable:
            raise ConfigError(f"{review.metadata_problem(args.repo, config.root)} No container was started.")
    state.ensure_profile(args.profile)
    writable_home = args.persist_home or upstream_args[:2] in (
        ["auth", "login"],
        ["auth", "logout"],
        ["auth", "org"],
    )
    docker.build_image(context, docker.IMAGE_TAG, _source_dir())
    # The checkout is read again after the build. A replacement at the same path during the build would
    # otherwise bind the metadata that was decided before it.
    if repo is not None:
        after = review.admit_metadata(repo, config.root)
        if not after.usable or after != admission:
            raise ConfigError(
                f"'{args.repo}' changed while its runner image was being built. Start the command again. "
                "No container was started."
            )
    cmd = docker.upstream_command(
        context=context,
        image=docker.IMAGE_TAG,
        auth_home=state.auth_home(args.profile),
        repo=repo,
        write_repo=args.write_repo,
        writable_home=writable_home,
        upstream_args=upstream_args,
        common_dir=admission.mount if admission else None,
        limits=config.runner_limits,
    )
    return docker.run_container(cmd)


def cmd_list(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    if not args.no_auth_check:
        docker.build_image(context, docker.IMAGE_TAG, _source_dir())
    rows = []
    now = time.time()
    for name, prof in config.profiles.items():
        used = len(state.window_stamps(name, now))
        if args.no_auth_check:
            auth = "unchecked"
        else:
            auth = "signed in" if _logged_in(context, state, name)[0] else "not signed in"
        repos = sorted(r.path for r in config.repos.values() if r.profile == name)
        reset_at = (state.provider_limit(name) or {}).get("reset_at")
        reset_check_time = time.time()
        provider_reset = (
            utc_iso(reset_at) if isinstance(reset_at, (int, float)) and reset_at > reset_check_time else None
        )
        rows.append(
            {
                "profile": name,
                "auth": auth,
                "used": used,
                "limit": prof.limit,
                "coderabbit_limit_resets_at": provider_reset,
                "repositories": repos,
            }
        )
    if args.json:
        print(json.dumps(rows, indent=2))
        return EXIT_OK
    table = Table(title="CodeRabbit profiles", title_justify="left", header_style="bold")
    table.add_column("Profile", style="bold", no_wrap=True)
    table.add_column("Sign-in", no_wrap=True)
    table.add_column("This hour", justify="right", no_wrap=True)
    table.add_column("Repositories", overflow="fold")
    for row in rows:
        if row["auth"] == "signed in":
            auth = Text("signed in", style="green")
        elif row["auth"] == "not signed in":
            auth = Text("not signed in", style="red")
        else:
            auth = Text(row["auth"], style="dim")
        used_style = "red" if row["used"] >= row["limit"] else "green"
        repos = Text("\n".join(row["repositories"]) or "(none)", style="" if row["repositories"] else "dim")
        hour = Text(f"{row['used']}/{row['limit']}", style=used_style)
        if row["coderabbit_limit_resets_at"]:
            reset = datetime.fromisoformat(row["coderabbit_limit_resets_at"].replace("Z", "+00:00")).astimezone()
            hour.append(f"\nCodeRabbit limit until {reset:%H:%M}", style="yellow")
        table.add_row(Text(row["profile"]), auth, hour, repos)
    console.print(table)
    return EXIT_OK


def cmd_history(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    if args.last is not None and args.last < 1:
        raise ConfigError("-n must be a positive integer")
    runs = state.read_runs(last=args.last)
    if args.json:
        records = [{**row, "evidence": state.read_evidence(row.get("request_id", ""))} for row in runs]
        print(json.dumps(records, indent=2))
        return EXIT_OK
    if not runs:
        console.print("[dim]No reviews have run yet. Start one with:[/] fluffle review <repo>")
        return EXIT_OK
    table = Table(title="Review runs", title_justify="left", header_style="bold")
    table.add_column("When", no_wrap=True)
    table.add_column("Profile", no_wrap=True, max_width=20)
    table.add_column("Repository", overflow="ellipsis", max_width=40)
    if args.wide:
        table.add_column("Branch", overflow="ellipsis", max_width=20)
    table.add_column("Result", no_wrap=True)
    table.add_column("ID", style="dim", no_wrap=True)
    styles = {"success": "green", "failure": "red", "blocked": "red", "incomplete": "yellow", "interrupted": "yellow"}
    for run in runs:
        result = run.get("result", "")
        cells = [
            Text(_local_time(run.get("started_at_utc", ""))),
            Text(run.get("profile", "")),
            Text(run.get("repository", "")),
        ]
        if args.wide:
            cells.append(Text(run.get("branch", "")))
        cells += [Text(result, style=styles.get(result, "")), Text(run.get("request_id", ""))]
        table.add_row(*cells)
    console.print(table)
    console.print(
        "[dim]Use the ID with fluffle logs <id> or fluffle stop <id>. --wide adds branches.[/]", highlight=False
    )
    return EXIT_OK


def _local_time(stamp: str) -> str:
    """'2026-12-01T12:08:15Z' -> '01 Dec 12:08' in this computer's time zone."""
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone().strftime("%d %b %H:%M")
    except (OSError, OverflowError, ValueError):  # not a date, or one this computer's time zone cannot show
        return stamp


def cmd_review(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    # Refuse before reading a key from standard input or a file.
    review.reject_inline_api_key(args.review_args)
    api_key = review.read_api_key(args.api_key_file)
    if not args.dry_run:
        review.warn_api_key_exposure(api_key)
    return review.run_review(
        config,
        state,
        repo_arg=args.repo,
        profile_override=args.profile,
        wait=args.wait,
        dry_run=args.dry_run,
        max_files=args.max_files,
        review_args=args.review_args,
        docker_context=context,
        source_dir=_source_dir(),
        preflight=args.preflight,
        request_id=os.environ.get(DASHBOARD_REQUEST_ID_ENV),
        api_key=api_key,
    )


_ATTEMPT_STYLES = {"complete": "green", "failure": "red", "refused": "red", "stopped": "yellow", "running": "cyan"}
_WORKER_EXITED = "worker exited"


def _attempt_status(run: dict) -> str:
    """The saved status, unless the worker died and nothing has recovered the attempt yet."""
    return _WORKER_EXITED if grouped.abandoned_run(run) else run["status"]


def _visible(value: object) -> str:
    """Saved text with each non-printable character as a visible escape, so a record cannot drive the terminal."""
    return "".join(char if char.isprintable() else char.encode("unicode_escape").decode("ascii") for char in str(value))


def _request_scope(request: dict) -> str:
    if not request["local"]:
        return f"{request['base'][:12]}..{request['head'][:12]}"
    return f"{'local edits and new files' if request['include_untracked'] else 'local edits'} on {request['head'][:12]}"


def _saved_attempts(store: RequestStore, request_id: str) -> list[dict]:
    """The attempts to display. Anything but a list of complete rows is a damaged record."""
    runs = store.runs(request_id)
    if not isinstance(runs, list):
        raise TypeError("the attempts are not a list")
    if not all(isinstance(run, dict) and {"id", "profile", "status"} <= run.keys() for run in runs):
        raise TypeError("an attempt is incomplete")
    return runs


def _attempts_table(runs: list[dict]) -> Table:
    ids = [_visible(run["id"]) for run in runs]
    table = Table(title="Attempts", title_justify="left", header_style="bold")
    # Run IDs are arguments to other commands, so a narrow terminal must not shorten them.
    table.add_column("Run ID", no_wrap=True, min_width=max(map(len, ids)))
    for column in ("Profile", "Status", "Details"):
        table.add_column(column, overflow="fold")
    for run_id, run in zip(ids, runs, strict=True):
        status = _attempt_status(run)
        details = [_visible(run["reason"])] if run.get("reason") else []
        if run.get("provider") == "pr-agent":
            details.insert(0, "PR-Agent (local diff)")
        if status == _WORKER_EXITED:
            details.append("Retry this attempt.")
        if run.get("retry_of"):
            details.append(f"Retry of {_visible(run['retry_of'])}")
        style = _ATTEMPT_STYLES.get(status, "yellow")
        table.add_row(
            Text(run_id), Text(_visible(run["profile"])), Text(_visible(status), style=style), Text("\n".join(details))
        )
    return table


def _print_request(store: RequestStore, request: dict) -> None:
    try:
        runs = _saved_attempts(store, request["id"])
        table = _attempts_table(runs) if runs else None
    except (AttributeError, LookupError, OverflowError, RecursionError, TypeError, ValueError) as exc:
        raise ConfigError(f"the saved attempts of request '{request['id']}' are damaged: {_visible(exc)}") from None
    summary = Table(title="Review request", title_justify="left", show_header=False, box=None)
    summary.add_column(style="dim", no_wrap=True)
    summary.add_column(overflow="fold")
    summary.add_row("ID", Text(request["id"], style="bold"))
    summary.add_row("Repository", Text(_visible(request["repository"])))
    summary.add_row("Change", Text(_visible(_request_scope(request))))
    summary.add_row("Created", Text(_visible(_local_time(request["created_at_utc"]))))
    if request.get("input_expired_at"):
        expired = f"expired {_visible(_local_time(request['input_expired_at']))}; it cannot be reviewed again"
        summary.add_row("Saved input", Text(expired, style="yellow"))
    console.print(summary)
    if table is None:
        console.print("[dim]No attempts yet.[/]")
        return
    console.print(table)
    console.print("[dim]Read an attempt with fluffle logs <run id>.[/]", highlight=False)


def _attempt_summary(store: RequestStore, request_id: str) -> str:
    """Count a request's attempts by status, such as '2 complete, 1 running'."""
    try:
        statuses = [_attempt_status(run) for run in _saved_attempts(store, request_id)]
    except (LookupError, OSError, OverflowError, RecursionError, TypeError, ValueError):
        # One damaged record must not hide the other requests, the same as in the JSON listing.
        return "unreadable"
    return ", ".join(f"{statuses.count(status)} {_visible(status)}" for status in dict.fromkeys(statuses)) or "none"


def _print_requests(store: RequestStore, requests: list[dict]) -> None:
    if not requests:
        console.print("[dim]No review requests yet. See:[/] fluffle request start --help")
        return
    table = Table(title="Review requests", title_justify="left", header_style="bold")
    table.add_column("Request ID", no_wrap=True, min_width=max(len(request["id"]) for request in requests))
    for column in ("Created", "Repository", "Attempts"):
        table.add_column(column, overflow="fold")
    for request in requests:
        created = _local_time(request["created_at_utc"])
        attempts = _attempt_summary(store, request["id"])
        if request.get("input_expired_at"):  # no new attempt can start, so the person should see it here
            attempts += "; input expired"
        table.add_row(
            Text(request["id"]), Text(_visible(created)), Text(_visible(request["repository"])), Text(attempts)
        )
    console.print(table)
    console.print("[dim]Use the ID with fluffle request show <id>.[/]")


def _detach_request(
    args: argparse.Namespace, manager: grouped.GroupedReviews, state: State, request: dict, runs: list[dict]
) -> int:
    """Hand the attempts to a background worker, with the same handoff the dashboard uses.

    The worker waits until the saved records name it as the owner. If it dies, those records show an owner
    that is gone, so Stop, Retry and the dashboard recover the attempts like any other.
    """
    request_id = request["id"]
    argv = [*_command_prefix(manager.config, state, manager.context), "request", "_execute", request_id]
    argv += [*(run["id"] for run in runs), "--await-launch"]
    if args.wait:
        argv.append("--wait")
    run_ids = {run["id"] for run in runs}
    owner: dict[str, object] = {}
    command = [*_same_command(manager.config, state, manager.context), "request"]
    show, stop = (
        " ".join(_shell_quote(part) for part in [*command, action, request_id]) for action in ("show", "stop")
    )

    def hand_over(worker_pid: int) -> None:
        manager.store.transfer_launch(request_id, run_ids, worker_pid)
        owner.update(launch_pid=worker_pid, launch_started=process_started(worker_pid))

    try:
        with state.transition():
            dashboard.spawn(argv, state.root / "launches", on_start=hand_over)
    except (OSError, RuntimeError, ValueError) as exc:
        message = "Could not launch the review worker. Retry the attempt."
        try:
            # The worker can die after it became the owner and before it got permission to start.
            dashboard.settle_worker_failure(
                state, manager.store, request_id, run_ids, message, worker_pid=owner.get("launch_pid")
            )
        except (OSError, ValueError):
            # Retry can refuse this attempt while its recorded owner seems alive. Stop always settles a pending one.
            message = f"Could not launch the review worker or save that. Stop the attempts, then retry: {stop}"
        print(f"error: {message} ({_visible(exc)})", file=sys.stderr)
        code = EXIT_FAIL
    else:
        print(f"Reviews run in the background. Follow them: {show}\nStop them: {stop}", file=sys.stderr)
        code = EXIT_OK
    # stdout holds only the JSON, so a script can read it. The saved attempts name the worker that owns them now.
    try:
        runs = [run for run in manager.store.runs(request_id) if run["id"] in run_ids]
    except (OSError, ValueError):
        runs = [{**run, **owner} for run in runs]  # as created, with the worker that took over
    print(json.dumps({"request": request, "runs": runs}, sort_keys=True))
    return code


def cmd_request(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    if args.request_action == "start":
        repo = _resolve_repo(config, args.repo)
        mapping = config.repos.get(onboard.repository_key(config, repo))
        if mapping:
            if not args.profile:
                args.profile = list(mapping.request_profiles)
            if not args.uncommitted and args.base is None:
                args.uncommitted = mapping.scope == "uncommitted"
                args.base = mapping.base
        if not args.profile:
            raise ConfigError("Pass --profile NAME or configure request profiles for this repository.")
        if not args.uncommitted and args.base is None:
            raise ConfigError("Pass --base REF for a committed review.")
    if args.request_action not in {"list", "show", "stop"}:
        # Record the daemon an attempt starts on; a later `docker context use` must not hide its container.
        context = docker.active_context(context)
        if context is None and not os.environ.get("DOCKER_HOST"):
            # Recovery must later reach the same daemon, so an attempt never starts on an unnamed one.
            raise ConfigError("Could not determine the active Docker context. Start Docker or pass --docker-context.")
    manager = grouped.GroupedReviews(config, state, context, _source_dir())
    if args.request_action == "start":
        request, runs = manager.create(
            str(repo),
            args.profile,
            base=args.base,
            local=args.uncommitted,
            include_untracked=args.include_untracked,
            **({"github_account": _github_login()} if args.record_github_account else {}),
        )
        if args.detach:
            return _detach_request(args, manager, state, request, runs)
        print(json.dumps({"request": request, "runs": runs}, sort_keys=True))
        return manager.execute(request["id"], runs, wait=args.wait)
    if args.request_action == "_execute":
        manager.store.read(args.request_id)
        expected = set(args.run_ids)
        runs = [run for run in manager.store.runs(args.request_id) if run["id"] in expected]
        if len(runs) != len(expected):
            raise ConfigError("One or more attempts do not belong to this request.")
        return manager.execute(args.request_id, runs, wait=args.wait)
    if args.request_action == "list":
        requests = manager.store.list(on_invalid=lambda warning: print(f"warning: {warning}", file=sys.stderr))
        if args.json:
            print(json.dumps(requests, sort_keys=True))
        else:
            _print_requests(manager.store, requests)
        return EXIT_OK
    if args.request_action == "show":
        request = manager.store.read(args.request_id)
        if not args.json:
            _print_request(manager.store, request)
        snapshot = manager.store.hosted(args.request_id)
        if args.json:
            result = {"request": request, "runs": manager.store.runs(args.request_id)}
            if snapshot is not None:
                result["hosted"] = snapshot
            print(json.dumps(result, sort_keys=True))
        elif snapshot is not None:
            console.print(Text(_visible(f"App reviews saved at {snapshot['saved_at_utc']}")))
            _print_hosted(snapshot)
    elif args.request_action == "add":
        runs = manager.add(args.request_id, args.profile, provider=args.provider)
        print(json.dumps(runs, sort_keys=True))
        return manager.execute(args.request_id, runs, wait=args.wait)
    elif args.request_action == "retry":
        runs = manager.retry(args.request_id, args.run_id)
        print(json.dumps(runs, sort_keys=True))
        return manager.execute(args.request_id, runs, wait=args.wait)
    else:
        print(json.dumps(manager.stop(args.request_id, args.run_id), sort_keys=True))
    return EXIT_OK


_HOSTED_SCOPES = {
    hosted.CURRENT: "newest commit",
    hosted.OUTDATED: "OLDER COMMIT",
    hosted.UNKNOWN: "UNKNOWN COMMIT",
}


def cmd_hosted(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    if args.number < 1:
        raise ConfigError("Pass the pull request's number, such as 12.")
    slug = onboard.origin_slug(_resolve_repo(config, args.repo))
    if slug is None:
        raise ConfigError("This repository has no 'origin' remote on GitHub, so there are no pull requests to read.")
    found = hosted.pull_request_reviews("/".join(slug), args.number)
    if args.save_to is not None:
        RequestStore(state).save_hosted(args.save_to, found)
    if args.json:
        print(json.dumps(found, sort_keys=True))
    else:
        _print_hosted(found)
    return EXIT_OK


def cmd_greptile(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    print(hosted.request_greptile(args.slug, args.number, post=args.post))
    return EXIT_OK


def _print_hosted(found: dict) -> None:
    pull = found["pull_request"]
    console.print(
        Text(_visible(f"{found['repository']} #{pull['number']} ({pull['state']}), newest commit {pull['head'][:12]}"))
    )
    if not found["reviews"]:
        console.print("No app has posted a review. An app that skipped or is still working may say so on GitHub only.")
        return
    table = Table(header_style="bold")
    for column in ("Reviewer", "Reviewed", "Commit", "State", "Comments"):
        table.add_column(column, overflow="fold")
    for row in found["reviews"]:
        cells = (
            row["reviewer"],
            _HOSTED_SCOPES[row["scope"]],
            (row["commit"] or "-")[:12],
            row["state"].lower().replace("_", " "),
            len(row["comments"]),
        )
        table.add_row(*(Text(_visible(cell)) for cell in cells))
    console.print(table)
    for row in found["reviews"]:
        console.print(Text(_visible(row["url"])), soft_wrap=True)
    console.print("[dim]The commit is where the review was posted. An app may have read only the latest changes.[/]")


def cmd_archive(args: argparse.Namespace) -> int:
    if args.archive_action == "export":
        if _config_path(args).is_file():
            _, state = _load(args)
        else:
            root = args.state_dir or os.environ.get("FLUFFLE_STATE_DIR") or user_state_dir()
            state = State(Path(root).expanduser().resolve())
        if args.recipient_file is None:
            path = archive.create_archive(state, args.path, include_requests=args.include_requests)
        else:
            path = archive.export_encrypted(
                state, args.path, args.recipient_file, include_requests=args.include_requests
            )
        print(path)
    elif args.archive_action == "verify":
        if args.identity_file is None:
            manifest = archive.verify_archive(args.path)
        else:
            manifest = archive.verify_encrypted(args.path, args.identity_file)
        print(f"Verified {len(manifest['files'])} archived files.")
    elif args.archive_action == "show":
        if args.identity_file is None:
            content = archive.read_artifact(args.path, args.run_id, args.artifact)
        else:
            content = archive.read_encrypted_artifact(args.path, args.identity_file, args.run_id, args.artifact)
        sys.stdout.write(content)
    else:
        destination = args.destination.expanduser().absolute()
        if destination.exists() or destination.is_symlink():
            raise ConfigError("Restore destination already exists. Choose a new directory.")
        if args.identity_file is None:
            checkout = archive.replay_request(args.path, args.request_id)
        else:
            checkout = archive.replay_encrypted_request(args.path, args.identity_file, args.request_id)
        with checkout as source:
            archive.copy_checkout(source, destination)
        print(destination)
    return EXIT_OK


def cmd_prune(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    older_than = retention.parse_duration(args.older_than)
    if args.identity_file is not None and args.archive is None:
        raise ConfigError("--identity-file needs --archive. Name the archive to verify before pruning.")
    files = None if args.archive is None else retention.archived_files(args.archive, args.identity_file)
    result = retention.prune(
        state,
        older_than=older_than,
        dry_run=args.dry_run,
        archive_files=files,
        docker_context=context,
        remove_fences=args.remove_fences,
    )
    verb = "Would remove" if result.dry_run else "Removed"
    table = Table(title=f"Prune older than {args.older_than}", title_justify="left", header_style="bold")
    for column in ("Artifact", "Found", verb, "Kept", "Why kept"):
        table.add_column(column, no_wrap=column != "Why kept")
    for name, tally in result.tallies.items():
        if tally.skipped is not None:
            table.add_row(name, "-", "-", "-", Text(f"skipped: {tally.skipped}", style="yellow"))
            continue
        reasons = ", ".join(f"{count} {reason}" for reason, count in sorted(tally.kept.items()))
        table.add_row(name, str(tally.found), str(tally.removed), str(sum(tally.kept.values())), Text(reasons))
    console.print(table)
    if result.dry_run:
        console.print("[dim]Dry run: nothing was removed.[/]")
    if args.archive is None:
        console.print("[dim]No --archive given: saved inputs past the cutoff are not checked against a backup.[/]")
    console.print("[dim]Run history and request records stay. Pruned items show as pruned or input expired.[/]")
    return EXIT_FAIL if result.failures else EXIT_OK


def cmd_worker_client(args: argparse.Namespace) -> int:
    if _config_path(args).is_file():
        _, state = _load(args)
    else:
        root = args.state_dir or os.environ.get("FLUFFLE_STATE_DIR") or user_state_dir()
        state = State(Path(root).expanduser().resolve())
    endpoint = SSHWorker(
        args.host,
        args.user,
        args.port,
        args.identity_file.expanduser(),
        args.known_hosts_file.expanduser(),
        args.worker_id,
    )
    if args.worker_action == "submit":
        run_id = args.run_id
        if run_id is None:
            run_id = worker_client.run_id()
            print(f"Remote review run ID: {run_id}", file=sys.stderr, flush=True)
        reply = worker_client.submit(state, endpoint, args.request_id, run_id, args.profile)
    else:
        reply = worker_client.operation(state, endpoint, args.worker_action, args.run_id)
    print(json.dumps(reply, sort_keys=True))
    return EXIT_OK


def _github_login() -> str:
    try:
        return onboard.gh_identity().login
    except onboard.GhError as exc:
        raise ConfigError(f"Could not record the GitHub login. {exc}") from None


def _launch_worker(args: argparse.Namespace, config: Config, state: State, context: str, run_id: str) -> None:
    command = [
        sys.executable,
        "-P",  # without it, -m imports from the current directory first, which can be the checkout under review
        "-m",
        "fluffle.cli",
        "--config",
        str(config.config_file),
        "--state-dir",
        str(state.root),
        "--docker-context",
        context,
        "worker",
        "_run",
        "--worker-id",
        args.worker_id,
        "--image",
        args.image,
    ]
    for profile in args.allow_profile:
        command.extend(("--allow-profile", profile))
    command.extend(("--checkout-root", str(args.checkout_root)))
    command.append(run_id)
    log = ensure_private_dir(state.root / "worker") / "launcher.log"
    with log.open("ab") as output:
        restrict(log, 0o600)
        # Use the fixed interpreter and module with policy and run ID passed as arguments.
        process = subprocess.Popen(  # nosec B603
            command, stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True
        )
    Thread(target=process.wait, daemon=True).start()


def cmd_worker(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    if args.worker_action == "prepare":
        if args.base is None and not args.uncommitted:
            raise ConfigError("Pass --base REF for a committed review.")
        repo = _resolve_repo(config, args.repo)
        if not repo.is_relative_to(config.root):
            raise ConfigError("Choose a repository inside the configured root.")
        admission = review.admit_metadata(repo, config.root)
        if not admission.usable:
            raise ConfigError(f"{review.metadata_problem(args.repo, config.root)} Nothing was saved.")
        request = RequestStore(state).create(
            repo,
            onboard.repository_key(config, repo),
            base=args.base or "HEAD",
            local=args.uncommitted,
            include_untracked=args.include_untracked,
            github_account=_github_login() if args.record_github_account else None,
            still_admitted=lambda: review.admit_metadata(repo, config.root) == admission,
        )
        print(json.dumps({"request_id": request["id"], "run_id": worker_client.run_id()}, sort_keys=True))
        return EXIT_OK
    if not context:
        raise ConfigError("Configure a named rootless Docker context on the worker first.")
    if args.worker_action == "login":
        config.profile(args.profile)
        docker.verify_worker_runtime(context, args.image)
        state.ensure_profile(args.profile)
        auth = state.auth_home(args.profile)
        return docker.run_container(
            docker.login_command(context, args.image, auth, [], rootless=True, limits=config.runner_limits)
        )

    profiles = {
        name: worker.WorkerProfile(config.profile(name).limit, state.auth_home(name)) for name in args.allow_profile
    }
    service = worker.WorkerService(state.root, args.worker_id, profiles)
    if args.worker_action == "_run":
        return service.run_job(
            args.run_id, config, state, context, _source_dir(), image=args.image, checkout_root=args.checkout_root
        )
    limit = worker._MAX_ENVELOPE
    raw = sys.stdin.buffer.readline(limit + 1)
    try:
        if len(raw) > limit:
            raise ConfigError("Worker request exceeds the maximum size.")
        request = json.loads(raw)
        response = service.handle(request)
        if request.get("op") == "status":
            response = service.status_job(response["run_id"], config, state, context, _source_dir(), image=args.image)
        elif request.get("op") == "stop" and response.get("status") == "stopping":
            response = service.stop_job(response["run_id"], config, state, context, _source_dir(), image=args.image)
        if request.get("op") in {"submit", "status"} and response.get("status") == "queued":
            try:
                _launch_worker(args, config, state, context, response["run_id"])
            except OSError as exc:
                print(f"Worker launch delayed: {type(exc).__name__}", file=sys.stderr)
    except (ValueError, docker.DockerError, OSError, RecursionError) as exc:
        print(f"Worker request rejected: {type(exc).__name__}", file=sys.stderr)
        response = {"worker_id": args.worker_id, "error": "request rejected"}
    print(json.dumps(response, sort_keys=True))
    return EXIT_OK


def _command_prefix(config: Config, state: State, context: str | None) -> list[str]:
    """This command line for a background worker, with the same config, state and context."""
    prefix = [
        sys.executable,
        "-P",  # `-m` alone imports from the current directory first, which can be the checkout under review
        "-m",
        "fluffle",
        "--config",
        str(config.source_path or config.config_file),
        "--state-dir",
        str(state.root),
    ]
    if context:
        return [*prefix, "--docker-context", context]
    # Without a flag the worker would read the settings record, which may have changed since startup.
    return [*prefix, "--started-without-context"]


def cmd_dashboard(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    tz = _resolve_tz(args.tz)
    if not args.serve:
        path = dashboard.write_snapshot(config, state, tz, state.root / "dashboard.html")
        print(f"Wrote {path}")
        if args.open:
            webbrowser.open(path.as_uri())
        return EXIT_OK
    # The dashboard's start button runs the same command line, so it uses the same config, state and context.
    prefix = _command_prefix(config, state, context)
    server = dashboard.serve(
        config,
        state,
        tz,
        args.port,
        docker_context=context,
        command_prefix=prefix,
        grouped=grouped.GroupedReviews(config, state, context, _source_dir()),
        state_dir_override=Path(args.state_dir or os.environ["FLUFFLE_STATE_DIR"])
        if args.state_dir or os.environ.get("FLUFFLE_STATE_DIR")
        else None,
        settings_loaded=getattr(args, "settings_loaded", False),
        docker_context_override=bool(_docker_context(args)),
    )
    address = f"http://127.0.0.1:{args.port}/"
    url = f"{address}?token={server.dashboard_token}"
    try:
        with ExitStack() as stack:
            opened = False
            if args.open:
                # Browser launchers expose their arguments. Keep the URL in a private file
                # until shutdown because the browser may read it after open() returns.
                folder = stack.enter_context(tempfile.TemporaryDirectory(prefix="fluffle-"))
                with tempfile.NamedTemporaryFile(
                    "w", dir=folder, suffix=".html", encoding="utf-8", delete=False
                ) as page:
                    page.write(f'<!doctype html><meta http-equiv="refresh" content="0;url={url}">')
                opened = webbrowser.open(Path(page.name).as_uri())
                if not opened:
                    print("Could not open a browser. Open this URL yourself.")
            if opened:
                # The browser has the token through the redirect page; keep it out of terminal scrollback.
                print(
                    f"Dashboard running at {address} (loopback only). Opened it in your browser. Press Ctrl+C to stop."
                )
            else:
                print(f"Dashboard running at {url} (loopback only). Press Ctrl+C to stop.")
                print("Keep this URL secret: anyone who has it can read reports and start reviews until you stop it.")
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return EXIT_OK


def cmd_batch(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    if args.jobs < 1:
        raise ConfigError("--jobs must be a positive integer")
    jobs = batch.parse_jobs(args.jobs_file.read_text(encoding="utf-8"))
    if not jobs:
        raise ConfigError("the jobs file has no jobs")
    # Resolve every job's profile before starting anything, so a bad line fails the whole batch early.
    profiles = {job: review.select_repo(config, job.repo, job.profile_override).profile for job in jobs}
    source = _source_dir()
    api_key = review.read_api_key(args.api_key_file)
    review.warn_api_key_exposure(api_key)

    cancellation = Event()

    def run_one(job: batch.Job) -> int:
        try:
            return review.run_review(
                config,
                state,
                repo_arg=job.repo,
                profile_override=job.profile_override,
                wait=args.wait,
                dry_run=False,
                max_files=review.DEFAULT_MAX_FILES,
                review_args=list(job.review_args),
                docker_context=context,
                source_dir=source,
                cancellation=cancellation,
                api_key=api_key,
            )
        except Exception as exc:
            print(f"error: {job.repo}: {exc}", file=sys.stderr)
            return EXIT_USAGE if isinstance(exc, ConfigError) else EXIT_FAIL

    results = batch.run_batch(
        jobs,
        profile_of=lambda job: profiles[job],
        limit_of=lambda name: config.profile(name).limit,
        run_one=run_one,
        max_workers=args.jobs,
        cancellation=cancellation,
    )
    console.print("\n[bold]Batch summary[/]")
    for job, rc in results:
        style = "green" if rc == EXIT_OK else "red"
        console.print(Text.assemble((f"  exit {rc:<3} ", style), f"{profiles[job]:<20} {job.repo}"))
    if cancellation.is_set():
        return EXIT_INTERRUPTED
    return review.aggregate_exit_codes(rc for _, rc in results)


def cmd_doctor(args: argparse.Namespace, config: Config | None, state: State | None, context: str | None) -> int:
    failures = 0

    def report(level: str, message: str) -> None:
        nonlocal failures
        if level == "FAIL":
            failures += 1
        print(f"[{level}] {message}")

    # requires-python is >=3.11, so pip refuses to install on older interpreters; report the version.
    report("PASS", f"Python {sys.version_info.major}.{sys.version_info.minor}")
    report("PASS" if os.name in ("posix", "nt") else "WARN", f"platform: {sys.platform}")

    for module in ("argcomplete", "rich"):
        try:
            importlib.import_module(module)
        except ImportError:
            report("FAIL", f"runtime dependency '{module}' is missing; reinstall with: uv tool install --force fluffle")
    origin = _install_origin()
    if origin is not None:
        report("WARN", f"fluffle runs from an editable checkout ({origin}); reinstall from a release for daily use")
    ok, detail = docker.check_daemon(context)
    report("PASS" if ok else "FAIL", f"Docker daemon: {detail}")

    settings_path = _selected_settings(args).resolve()
    report("PASS", f"settings file: {settings_path}")
    if config is None:
        report("FAIL", "the settings file could not be loaded (see check-config)")
    else:
        report("PASS", f"settings: {len(config.profiles)} profile(s), {len(config.repos)} repo mapping(s)")
        if state is not None and os.name == "posix" and state.root.exists():
            perms = state.root.stat().st_mode & 0o777
            if perms & 0o077:
                report("WARN", f"state directory is readable by others ({oct(perms)}); run: chmod 700 {state.root}")
            else:
                report("PASS", f"state directory permissions: {oct(perms)}")
    if os.name != "posix":
        report("WARN", "this OS has no POSIX permission bits; keep the state directory on an encrypted, private disk")
    if not (Path(_source_dir()) / "Dockerfile").is_file():
        report("FAIL", f"Dockerfile not found in {_source_dir()}; set FLUFFLE_SOURCE")
    else:
        report("PASS", "Dockerfile present")
    return EXIT_FAIL if failures else EXIT_OK


def _install_origin() -> str | None:
    """The source folder of an editable install, which can drift from its dependencies; None otherwise."""
    try:
        raw = importlib.metadata.distribution("fluffle").read_text("direct_url.json")
        record = json.loads(raw or "{}")
    except (importlib.metadata.PackageNotFoundError, ValueError):
        return None
    if isinstance(record, dict) and isinstance(record.get("dir_info"), dict) and record["dir_info"].get("editable"):
        return str(record.get("url", "")).removeprefix("file://")
    return None


def _convert_legacy(args: argparse.Namespace, legacy: Path, settings: Path) -> bool:
    """Offer to convert old-format settings to config.toml. True when the conversion succeeded."""
    question = f"Convert the old-format settings in {legacy} to {settings.name}?"
    convert = args.yes and not args.check
    if not args.check and not args.yes:
        try:
            # Piped input could hold a blank line, which would accept the default without anyone answering.
            convert = _has_terminal() and Confirm.ask(question, default=True, console=console)
        except EOFError:
            convert = False
        if not _has_terminal():
            print("[INFO] No terminal to ask on. Pass --yes to convert without a question.")
    if not convert:
        try:
            parse_legacy_config(legacy)
        except ConfigError as exc:
            print(f"[FAIL] {legacy} cannot be converted yet: {exc}")
        print(f"[FAIL] {legacy_message(legacy, settings, default=_is_default_settings(settings))}")
        return False
    try:
        _, backup = onboard.convert_legacy(legacy, settings)
    except ConfigError as exc:
        print(f"[FAIL] could not convert {legacy}: {exc}")
        return False
    print(f"[PASS] converted {legacy} to {settings}")
    print(f"[INFO] a copy of the old file is in {backup}; the original stays in place for older Fluffle builds")
    return True


def _setup_answer(args: argparse.Namespace, question: str) -> bool:
    """Agreement to run one setup command. Without a terminal nobody can agree, so setup prints the command instead."""
    if args.yes:
        return True
    try:
        return _has_terminal() and Confirm.ask(question, default=True, console=console)
    except EOFError:
        return False


def _legacy_context(legacy: Path) -> str | None:
    """The Docker context in old settings that were not converted, also when another setting there is unusable."""
    try:
        return legacy_document(legacy.read_text(encoding="utf-8")).get("context")
    except (OSError, UnicodeDecodeError, ConfigError):
        return None  # The conversion check already said what is wrong.


def cmd_setup(args: argparse.Namespace, context: str | None) -> int:
    settings = _selected_settings(args).resolve()
    settings_valid = True
    settings_explicit = args.config is not None or bool(os.environ.get("FLUFFLE_CONFIG"))
    repository_mapped = False
    legacy = legacy_settings(settings)
    if legacy is not None:
        settings_valid = _convert_legacy(args, legacy, settings)
    if settings.is_file():
        try:
            parsed = parse_config(settings)
            context = context or parsed.docker_context
            repository_mapped = bool(parsed.repos)
        except ConfigError as exc:
            print(f"[FAIL] {exc}")
            settings_valid = False
            if settings.name == LEGACY_FILE_NAME:
                context = context or _legacy_context(settings)
    elif legacy is not None:
        context = context or _legacy_context(legacy)
    elif settings_explicit or settings.exists():
        problem = "does not exist" if not settings.exists() else "is not a regular file"
        print(f"[FAIL] selected settings file {problem}: {settings}")
        settings_valid = False
    ready = setup.run_setup(
        home=user_config_dir(),
        settings_path=settings,
        context=context,
        source_dir=_source_dir(),
        image=docker.IMAGE_TAG,
        check_only=args.check,
        ask=lambda question: _setup_answer(args, question),
    )
    if not (ready and settings_valid):
        print("Fix the items above, then run `fluffle setup` again.")
        return EXIT_FAIL
    # Until a repository is mapped (the dashboard can save a root alone), the next step is still `fluffle add`.
    next_step = setup.REVIEW_COMMAND if repository_mapped else setup.NEXT_STEP_COMMAND
    print(f"Fluffle is ready. Next step: {next_step}")
    return EXIT_OK


def cmd_check_config(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    policy.load(state)
    print(f"OK: {config.config_file}")
    print(f"Review policy: {state.root / 'reviewers.toml'}")
    print(policy.onboarding(state))
    print(f"root: {config.root}")
    for prof in config.profiles.values():
        repos = [r.path for r in config.repos.values() if r.profile == prof.name]
        print(f"profile {prof.name}: {prof.limit}/hour, {len(repos)} repo(s)")
        included = (state.provider_limit(prof.name) or {}).get("included")
        if isinstance(included, int) and prof.limit > included:
            print(
                f"warning: CodeRabbit last reported {included} included reviews for {prof.name}, below its "
                f"limit of {prof.limit}. Lower the limit, or check that the repository is connected to your "
                "CodeRabbit organization (unmatched repositories use the free allowance)."
            )
    return EXIT_OK


def _resolve_repo(config: Config, arg: str) -> Path:
    """A repository folder inside the root. A relative path is taken from here first, then from the root."""
    return onboard.resolve_repo(config.root, arg, Path.cwd(), config_file=config.config_file)


def _choose_profile(args: argparse.Namespace, config: Config, repo: Path, command: list[str]) -> tuple[str, str]:
    """The profile to use, and a sentence saying why. Uses GitHub when no --profile is given.

    ``command`` is fluffle with the global options to keep in a command the person can paste.
    """
    if args.profile:
        return args.profile, "chosen with --profile"
    slug = onboard.origin_slug(repo)
    if slug is None:
        other = onboard.other_origin(repo)
        if other is not None:
            onboard.check_limit(args.limit)  # rather than print a command that cannot work
            # The same name on another service can be another person, so a profile is suggested, never chosen.
            name = other.owner if other.owner in config.profiles else "NAME"
            step = [*command, "add", str(repo), "--profile", name]
            if name == "NAME" and args.limit != NEW_PROFILE_LIMIT:
                step += ["--limit", str(args.limit)]  # only a new profile takes it; an existing one keeps its own
            step = " ".join(_shell_quote(part) for part in step)
            known = ", ".join(config.profiles)
            raise ConfigError(
                f"this repository's 'origin' is {other.place}. Fluffle matches only GitHub owners to an account, so "
                f"choose the CodeRabbit profile yourself: `{step}`."
                + (f" Profiles you have: {known}." if known else " A new name creates a profile.")
            )
        raise ConfigError(
            "this repository has no GitHub 'origin' remote that Fluffle can match to an account. Pass --profile NAME."
        )
    owner = slug[0]
    try:
        identity = onboard.gh_identity()
    except onboard.GhError as exc:
        raise ConfigError(f"{exc} Or pass --profile NAME.") from None
    relation = onboard.owner_relation(owner, identity)
    if relation is None:
        raise ConfigError(
            f"the repository belongs to '{owner}', which is neither your GitHub account ('{identity.login}') "
            "nor an organization you belong to. Pass --profile NAME to choose."
        )
    return owner, f"GitHub owner '{owner}' is {relation}"


def cmd_add(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    repo = _resolve_repo(config, args.repo)
    rel = onboard.repository_key(config, repo)
    existing = config.repos.get(rel)
    if existing is not None and args.profile in (None, existing.profile):
        console.print(f"[green]Already onboarded.[/] {rel} uses profile [bold]{existing.profile}[/].")
        return EXIT_OK
    move_from = existing.profile if existing is not None else None
    command = _same_command(config, state, context)
    # Moving a repository changes an earlier choice, so only a person at a terminal can agree to it here.
    if move_from is not None and (args.yes or not _has_terminal()):
        raise ConfigError(onboard.already_mapped_message(config, rel, args.profile, args.limit, command))
    profile, reason = _choose_profile(args, config, repo, command)
    limit = config.profiles[profile].limit if profile in config.profiles else args.limit

    table = Table(title="Onboard repository", title_justify="left", show_header=False, box=None)
    table.add_column(style="dim", no_wrap=True)
    table.add_column(overflow="fold")
    table.add_row("Repository", Text(rel, style="bold"))
    table.add_row("Why this profile", reason)
    table.add_row("Review checks", Text(policy.summary(state)))
    if move_from is not None:
        table.add_row("Current profile", Text(move_from))
    table.add_row("Profile", Text(profile, style="bold"))
    table.add_row("Reviews per hour", str(limit) + (" (existing profile)" if profile in config.profiles else " (new)"))
    console.print(table)
    if move_from is not None:
        try:
            move = Confirm.ask(f"Move this repository from {move_from} to {profile}?", default=False, console=console)
        except EOFError:
            move = False
        if not move:
            console.print(Text(onboard.already_mapped_message(config, rel, profile, limit, command)), soft_wrap=True)
            return EXIT_OK
    elif not args.yes and not Confirm.ask("Add this repository?", default=True, console=console):
        console.print("[yellow]Cancelled. Nothing changed.[/]")
        return EXIT_OK

    backup = onboard.add_mapping(
        config.config_file, profile, limit, rel, move_from=move_from, expected_root=config.root, command=command
    )
    config = parse_config(config.config_file)
    if backup is None:  # another command saved the same mapping while this one was asking
        console.print(f"[green]Already onboarded.[/] {rel} uses profile [bold]{profile}[/].")
    else:
        done = "Moved" if move_from is not None else "Onboarded"
        console.print(f"[green]{done}.[/] {escape(rel)} → {profile}. Saved in {escape(str(config.config_file))}.")
        console.print(f"[dim]The previous settings are in {escape(str(backup))}.[/]")
    login_command = _login_command(config, state, context, profile)

    try:
        signed_in, _ = _logged_in(context, state, profile)
    except (docker.DockerError, OSError) as exc:
        console.print(
            Text(f"Could not check the sign-in ({exc}). Start Docker, then run:", style="yellow"),
            login_command,
            soft_wrap=True,
        )
        return EXIT_OK
    if signed_in:
        console.print(f"CodeRabbit is already signed in for [bold]{profile}[/]. You can review now.")
        return EXIT_OK
    if args.yes:
        console.print("Next step:", login_command, soft_wrap=True)
        return EXIT_OK
    console.print(
        f"CodeRabbit needs a sign-in for profile [bold]{profile}[/]. A browser window opens. "
        "Sign in with the CodeRabbit account you want to use for this profile."
    )
    if Confirm.ask("Sign in to CodeRabbit now?", default=True, console=console):
        return cmd_login(argparse.Namespace(profile=profile, login_args=[]), config, state, context)
    console.print("Later, run:", login_command, soft_wrap=True)
    return EXIT_OK


def _has_terminal() -> bool:
    """True when a person can answer a question. Python sets stdin to None when it was closed at startup."""
    return sys.stdin is not None and sys.stdin.isatty()


def _same_command(config: Config, state: State, context: str | None) -> list[str]:
    """fluffle with the settings, state and context this command used, to start a command the person can paste."""
    command = ["fluffle", "--config", str(config.config_file), "--state-dir", str(state.root)]
    return [*command, "--docker-context", context] if context else command


def _login_command(config: Config, state: State, context: str | None, profile: str) -> Text:
    """The sign-in command for a profile, with the settings, state and context this command used."""
    command = [*_same_command(config, state, context), "login", "--", profile]
    return Text(" ".join(_shell_quote(part) for part in command), style="bold")


def _print_saved(config: Config, message: str) -> None:
    """Report a settings change, where it was saved, and where the previous version is."""
    console.print(Text.assemble(message, f" Saved in {config.config_file}."), soft_wrap=True)
    backups = config.config_file.parent / BACKUP_DIR_NAME
    console.print(Text(f"The previous settings are in {backups}.", style="dim"), soft_wrap=True)


def cmd_map(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    repo = _resolve_repo(config, args.repo)
    rel = onboard.repository_key(config, repo)
    mapping = config.repos.get(rel)
    previous = mapping.profile if mapping is not None else None
    updated = onboard.set_mapping(config.config_file, str(repo), args.profile, previous, expected_checkout=str(repo))
    # Another command may have moved root to a folder above.
    rel = onboard.repository_key(updated, repo)
    if previous == args.profile:
        console.print(Text(f"Nothing changed. {rel} already uses profile {previous}."), soft_wrap=True)
        return EXIT_OK
    _print_saved(updated, f"Mapped {rel} to {args.profile}" + (f" (was {previous})." if previous else "."))
    return EXIT_OK


def _mapped_key(config: Config, arg: str) -> str:
    """The mapping a repository argument names. The checkout may be gone, or be a symlink listed by its own name.

    The path as typed wins, so removing a symlink's own mapping leaves the mapping of its target alone.
    """
    located = onboard.locate_repo(config.root, arg, Path.cwd())
    # A deleted checkout is not found from here, so look for its mapping here before one with this name under root.
    keys = [*_keys_for(config, Path.cwd() / onboard.repository_path(arg)), *_keys_for(config, located)]
    for key in keys:
        saved = onboard.mapped_key(config, key)  # the name as typed, else another spelling of it
        if saved in config.repos:
            return saved
    raise ConfigError(
        f"{located} is not mapped to a profile. Nothing changed. "
        f"Run `{settings_command(config.config_file, 'list --no-auth-check')}` to see mapped repositories."
    )


def _keys_for(config: Config, located: Path) -> list[str]:
    """The keys a path could be mapped under: as typed, under its real parent folder, and as its target."""
    # '..' after a symlink means the parent of its target, so resolve everything but the last name.
    typed = (
        os.path.abspath(located)
        if ".." not in located.parts
        else os.path.join(os.path.realpath(located.parent), located.name)
    )
    # The saved root is resolved, so a name typed through a symlinked root is under it only once its folder is.
    named = os.path.join(os.path.realpath(os.path.dirname(typed)), os.path.basename(typed))
    return [
        Path(path).relative_to(config.root).as_posix()
        for path in (typed, named, os.path.realpath(located))
        if Path(path).is_relative_to(config.root)
    ]


def cmd_unmap(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    rel = _mapped_key(config, args.repo)
    updated, previous = onboard.remove_mapping(config.config_file, rel, expected_root=config.root)
    _print_saved(updated, f"Unmapped {rel} (was {previous}).")
    return EXIT_OK


def cmd_profile(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    if args.profile_action == "add":
        updated = onboard.add_profile(config.config_file, args.profile, args.limit)
        _print_saved(updated, f"Added profile {args.profile} with {args.limit} reviews per hour.")
        console.print("Next step:", _login_command(updated, state, context, args.profile), soft_wrap=True)
        return EXIT_OK
    updated, previous = onboard.set_limit(config.config_file, args.profile, args.limit)
    if previous == args.limit:
        console.print(f"Nothing changed. {args.profile} already has {previous} reviews per hour.", soft_wrap=True)
        return EXIT_OK
    _print_saved(updated, f"Set {args.profile} to {args.limit} reviews per hour (was {previous}).")
    return EXIT_OK


def cmd_root(args: argparse.Namespace) -> int:
    """Change root. Runs before the settings are loaded, because loading fails once the old root is gone."""
    settings = _config_path(args)
    if not settings.is_file():
        raise ConfigError(_no_settings_message(args, settings))
    try:
        settings = resolve_path(settings.absolute())
        root = spelled_on_disk(resolve_path(args.path.expanduser().absolute()))
    except (OSError, RuntimeError) as exc:
        raise ConfigError(f"cannot resolve {args.path}: {exc}") from None
    updated = onboard.set_root(settings, root)
    if updated is None:
        console.print(Text(f"Nothing changed. root is already {root}."), soft_wrap=True)
        return EXIT_OK
    _print_saved(updated, f"Set root to {updated.root}. Mapped repositories found there: {len(updated.repos)}.")
    return EXIT_OK


def cmd_stop(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    request_id = args.request_id
    valid_id = REQUEST_ID_RE.fullmatch(request_id) is not None
    if valid_id:
        outcome = grouped.GroupedReviews(config, state, context, _source_dir()).stop_run(request_id)
        if outcome is not None:
            if not outcome["stop_requested"]:
                console.print(Text(f"Attempt status: {outcome['status']}"))
                return EXIT_OK
            if outcome["status"] == "stopped":
                console.print("Stop requested. The attempt is stopped.")
            elif outcome["docker_confirmed"]:
                console.print("Stop requested. Docker confirmed the stop. Check the attempt for its final status.")
            elif outcome["docker_confirmed"] is None:
                console.print("Stop requested. The local review is stopping. Check the attempt for its final status.")
            else:
                console.print("Stop requested. Docker has not confirmed the stop.")
            return EXIT_OK
    info = state.running_info(request_id) if valid_id else None
    if info is None:
        console.print(Text(f"No review with id {request_id} is in progress. See fluffle runs.", style="yellow"))
        return EXIT_FAIL
    if info.get("status") == "waiting" and state.stop_queued(request_id):
        # The waiting runner checks for this marker and cleans up itself, on every platform.
        console.print("Cancel requested for the queued review. Its runner drops it at its next check.")
        return EXIT_OK
    if not review.stop_running(state, context, request_id):
        console.print(f"[yellow]Docker has not confirmed the stop of {request_id} yet.[/] Try again in a moment.")
        return EXIT_FAIL
    console.print(f"Stop sent to review {request_id}. Check finished runs for its result.")
    return EXIT_OK


def cmd_logs(args: argparse.Namespace, config: Config, state: State, context: str | None) -> int:
    request_id = args.request_id
    if not REQUEST_ID_RE.fullmatch(request_id):
        console.print("[red]That is not a review id.[/]")
        return EXIT_USAGE
    live = state.running_log(request_id)
    if live.is_file():
        sys.stdout.write(live.read_text(encoding="utf-8", errors="replace"))
        return EXIT_OK
    info = state.running_info(request_id)
    if info is not None and info.get("provider") != "pr-agent":  # a local review has no container of this name
        data = docker.container_logs(context, f"fluffle-{request_id}")
        if data is not None:
            sys.stdout.write(data.decode("utf-8", errors="replace"))
            return EXIT_OK
    row = state.find_run(request_id)
    report = state.report_file(row.get("output_path") if row else None)
    if report is not None and report.is_file():
        sys.stdout.write(report.read_text(encoding="utf-8", errors="replace"))
        return EXIT_OK
    retained = state.read_retained_log(request_id)
    if retained is not None:
        sys.stdout.write(retained)
        return EXIT_OK
    pruned = state.pruned_runs().get(request_id)
    if pruned:
        names = " and ".join(sorted(pruned))
        console.print(
            Text(
                f"fluffle prune removed the {names} for {request_id} on {max(pruned.values())}. "
                "Its history row stays. "
                "An archive made before pruning can still show it: fluffle archive show ARCHIVE ID.",
                style="yellow",
            )
        )
        return EXIT_FAIL
    console.print(f"[yellow]No output is stored for {request_id}.[/]")
    return EXIT_FAIL


def cmd_home(context: str | None) -> int:
    """'fluffle' with no arguments: what it does and what to run next."""
    console.print(Panel.fit("[bold]fluffle[/]  CodeRabbit reviews for your local repositories", border_style="cyan"))
    groups = {
        "Get started": [
            (setup.SETUP_COMMAND, "Prepare Git, Docker and the runner"),
            (setup.NEXT_STEP_COMMAND, "Map a repository and sign in"),
            (setup.REVIEW_COMMAND, "Review a repository"),
            (setup.DASHBOARD_COMMAND, "Open the live dashboard"),
        ],
        "Profiles and usage": [
            ("fluffle list", "Show profiles and repositories"),
            ("fluffle status", "Check profile sign-in"),
            ("fluffle map REPO PROFILE", "Move a repository to a profile"),
            ("fluffle profile --help", "Add a profile or set its target"),
            ("fluffle usage PROFILE", "Check the CodeRabbit allowance"),
            ("fluffle upstream PROFILE -- help", "List CodeRabbit commands"),
        ],
        "Run reviews": [
            ("fluffle request --help", "Review a change with several profiles"),
            ("fluffle batch FILE", "Run reviews from a jobs file"),
            ("fluffle worker --help", "Run reviews on an enrolled worker"),
        ],
        "Track reviews": [
            ("fluffle runs", "List recent reviews"),
            ("fluffle logs <id>", "Read review output or a report"),
            ("fluffle stop <id>", "Stop a running review"),
            ("fluffle hosted REPO PR", "Show app reviews on a pull request"),
            ("fluffle greptile OWNER/REPO PR", "Preview a Greptile review request"),
            ("fluffle archive --help", "Back up and verify review artifacts"),
            ("fluffle prune --dry-run", "Preview deleting old artifacts"),
        ],
        "Tools and help": [
            ("fluffle doctor", "Check Docker, Python and settings"),
            ("fluffle completion --help", "Enable shell completion"),
            ("fluffle --help", "Show all commands and options"),
        ],
    }
    table = Table.grid(padding=(0, 2))
    table.add_column()
    stacked = console.width < 72
    if not stacked:
        table.add_column()
    for title, commands in groups.items():
        table.add_row(Text(title, style="bold underline"))
        for command, description in commands:
            label = Text(command, style="bold cyan")
            if stacked:
                table.add_row(label)
                table.add_row(f"  {description}")
            else:
                table.add_row(label, description)
    console.print(table)
    return EXIT_OK


COMMAND_ALIASES = {"runs": "history", "dash": "dashboard", "check": "check-config"}

COMMANDS = {
    "add": cmd_add,
    "map": cmd_map,
    "unmap": cmd_unmap,
    "profile": cmd_profile,
    "stop": cmd_stop,
    "logs": cmd_logs,
    "request": cmd_request,
    "hosted": cmd_hosted,
    "greptile": cmd_greptile,
    "worker": cmd_worker,
    "login": cmd_login,
    "status": cmd_status,
    "list": cmd_list,
    "usage": cmd_usage,
    "upstream": cmd_upstream,
    "history": cmd_history,
    "review": cmd_review,
    "dashboard": cmd_dashboard,
    "check-config": cmd_check_config,
    "batch": cmd_batch,
    "prune": cmd_prune,
}


def parse_argv(argv: Sequence[str]) -> argparse.Namespace:
    """Parse the command line. For 'review', anything after a '--' goes to CodeRabbit verbatim."""
    argv = list(argv)
    tail: list[str] = []
    parser = build_parser()
    autocomplete(parser)
    args = parser.parse_args(argv)
    if args.command == "review" and "--" in argv[argv.index("review") + 1 :]:
        cut = argv.index("--", argv.index("review") + 1)
        args, tail = parser.parse_args(argv[:cut]), argv[cut + 1 :]
    if args.command is not None:
        args.command = COMMAND_ALIASES.get(args.command, args.command)
    if args.command == "review":
        if {"-h", "--help"}.intersection(args.review_args):
            parser.parse_args(["review", "--help"])
        split_review_args(args)
        args.review_args = [*args.review_args, *tail]
    if args.command == "login":
        head, relogin, upstream = _split_login(argv)
        if {"-h", "--help"}.intersection(head):
            parser.parse_args(["login", "--help"])
        args = parser.parse_args(head)
        args.relogin = args.relogin or relogin
        args.login_args = [*args.login_args, *upstream]
    return args


_GLOBAL_VALUE_OPTIONS = {"--config", "--state-dir", "--docker-context"}


def _split_login(argv: list[str]) -> tuple[list[str], bool, list[str]]:
    """Split a 'login' command line into (argparse head, --relogin seen, upstream arguments).

    A '--' before the profile is kept in the head for argparse, and the token after it is the profile verbatim
    (so '--relogin' there is a profile name, not a flag). Profile names never start with '-', so the first '--'
    after the profile is the wrapper separator and is dropped; every later '--' is kept. When other tokens sit
    between the profile and that separator, they reach CodeRabbit before the upstream arguments, so the separator
    is kept as well and the upstream arguments stay protected from option parsing.
    """
    start = (
        next(i for i, tok in enumerate(argv) if tok == "login" and (i == 0 or argv[i - 1] not in _GLOBAL_VALUE_OPTIONS))
        + 1
    )
    head, relogin, profile_seen, verbatim, extras = argv[:start], False, False, False, False
    for i in range(start, len(argv)):
        tok = argv[i]
        if verbatim:
            verbatim, profile_seen = False, True
            head.append(tok)
            continue
        if tok == "--":
            if profile_seen:
                return head, relogin, argv[i:] if extras else argv[i + 1 :]
            verbatim = True
            head.append(tok)
            continue
        if tok == "--relogin":
            relogin = True
        else:
            extras = extras or profile_seen
            profile_seen = profile_seen or not tok.startswith("-")
            head.append(tok)
    return head, relogin, []


def user_config_dir(platform: str = os.name, env: Mapping[str, str] = os.environ) -> Path:
    """The shared per-user settings root: ~/.fluffle on macOS, Linux and Windows."""
    return Path.home() / ".fluffle"


def _selected_settings(args: argparse.Namespace) -> Path:
    """--config, then $FLUFFLE_CONFIG, then the user config folder."""
    if args.config:
        return Path(args.config).expanduser()
    if os.environ.get("FLUFFLE_CONFIG"):
        return Path(os.environ["FLUFFLE_CONFIG"]).expanduser()
    return user_config_dir() / SETTINGS_FILE_NAME


def _is_default_settings(path: Path) -> bool:
    """True when a plain command selects this file, so advice can leave --config out."""
    default = (user_config_dir() / SETTINGS_FILE_NAME).resolve()
    selected = os.environ.get("FLUFFLE_CONFIG")
    return path.resolve() == default and (not selected or Path(selected).expanduser().resolve() == default)


def _config_path(args: argparse.Namespace) -> Path:
    """The selected settings file. Refuses while old-format settings wait for conversion."""
    path = _selected_settings(args)
    legacy = legacy_settings(path)
    if legacy is not None:
        # Refuse to start over with empty settings while old-format ones exist; setup converts them.
        raise ConfigError(legacy_message(legacy, path, default=_is_default_settings(path)))
    return path


def _first_run_repo(repo_arg: str) -> Path:
    """The repository a first 'fluffle add' names. Checked before any settings file is written."""
    repo = Path(repo_arg).expanduser()
    repo = (repo if repo.is_absolute() else Path.cwd() / repo).resolve()
    if not onboard.has_git_marker(repo):
        raise ConfigError(f"not a Git repository: {repo}. No settings were written.")
    return repo


def main(argv: Sequence[str] | None = None) -> int:
    if os.name == "nt":  # pragma: no cover - Windows only: CreateProcess otherwise tries the current directory first
        # The current directory can be the checkout under review, which must not supply git, docker or gh.
        os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"
    try:
        args = parse_argv(sys.argv[1:] if argv is None else argv)
        if args.command == "completion":
            # shellcode renders a template for the selected shell. It does not execute it.
            script = shellcode(["fluffle"], shell=args.shell)  # nosec B604
            print(script, end="")
            return EXIT_OK
        if args.command == "request" and args.request_action == "_execute":
            if args.await_launch and sys.stdin.read(1) != "1":
                raise ConfigError("The launcher closed before handing off the review. Retry the attempt.")
        context = _docker_context(args)
        if args.command is None:
            return cmd_home(context)
        if args.command == "coderabbit-version":
            settings = _config_path(args)
            if settings.is_file():
                context = context or parse_config(settings).docker_context
            docker.build_image(context, docker.IMAGE_TAG, _source_dir())
            print(docker.coderabbit_version(context, docker.IMAGE_TAG))
            return EXIT_OK
        if args.command == "add" and not _config_path(args).is_file():
            # First run: settings are written only after the repository is checked and the person agrees.
            config_file = _config_path(args)
            repo = _first_run_repo(args.repo)
            if not args.yes and not Confirm.ask(
                escape(f"No settings yet. Create {config_file} with root {repo.parent} and add this repository?"),
                default=True,
                console=console,
            ):
                console.print("[yellow]Cancelled. Nothing changed.[/]")
                return EXIT_OK
            onboard.create_config(config_file, repo.parent, private_parent=config_file.parent == user_config_dir())
            console.print(escape(f"Created {config_file.resolve()} with root {repo.parent}."))
        if args.command == "setup":
            return cmd_setup(args, context)
        if args.command == "root":
            return cmd_root(args)
        if args.command == "archive":
            return cmd_archive(args)
        if args.command == "worker" and args.worker_action in {"submit", "status", "stop", "fetch"}:
            return cmd_worker_client(args)
        if args.command == "doctor":
            try:
                config, state = _load(args)
                context = context or config.docker_context
            except ConfigError as exc:
                print(f"[FAIL] {exc}")
                config, state = None, None
            return cmd_doctor(args, config, state, context)
        try:
            config, state = _load(args)
            if args.started_without_context and config.docker_context is not None:
                raise ConfigError("the Docker context changed in the settings file; restart the dashboard to apply it")
        except ConfigError as exc:
            # Dashboard workers receive the state directory explicitly and can record a
            # settings error even if the dashboard closed after spawning the worker.
            if args.command == "request" and args.request_action == "_execute" and args.state_dir is not None:
                state = State(args.state_dir)
                store = RequestStore(state)
                with state.transition():
                    for run in store.runs(args.request_id):
                        if run["id"] in args.run_ids and run["status"] == "pending":
                            store.update_run(args.request_id, run["id"], status="failure", reason=str(exc))
            raise
        context = context or config.docker_context
        return COMMANDS[args.command](args, config, state, context)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except (docker.DockerError, TimeoutError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_FAIL
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return EXIT_INTERRUPTED


if __name__ == "__main__":
    sys.exit(main())

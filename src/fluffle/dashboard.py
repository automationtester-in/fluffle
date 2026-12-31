"""Local review dashboard.

* snapshot: ``dashboard.html`` written into the state directory. Works offline, no server.
* served:   ``fluffle dashboard --serve`` on 127.0.0.1 only. Refreshes live: running reviews,
            finished runs, quota, and report viewing. Every request reads the state files,
            so nothing is hardcoded.

The page has no external scripts, styles, fonts, or images, and no inline style attributes
(the Content-Security-Policy forbids them). Review text is inserted with textContent.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import logging
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from html import escape as escape_html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from fluffle import docker, onboard, policy, review, setup
from fluffle.config import Config, ConfigError, contained_path, parse_config, safe_repository_key
from fluffle.grouped import (
    GroupedReviews,
    abandoned_run,
    attempt_owner,
    recovery_history,
    settle_abandoned,
    terminal_cleanup_pending,
)
from fluffle.request_store import RequestStore
from fluffle.state import (
    DASHBOARD_REQUEST_ID_ENV,
    REQUEST_ID_RE,
    RETAINED_LOG_SECONDS,
    RUNS_HEADER,
    State,
    ensure_private_dir,
    make_request_id,
    parse_utc_iso,
    restrict,
)

MAX_REPORT_BYTES = 5 * 1024 * 1024
MAX_BODY_BYTES = 16 * 1024
# Browsers never send this header cross-site without a CORS preflight, which this server does not answer.
ACTION_HEADER = "X-Fluffle"
MAX_LOG_CHUNK = 256 * 1024
# Seconds a client socket may sit idle in one read or write before the server drops the connection.
HANDLER_TIMEOUT_SECONDS = 30
# How much of a refused request's body to read, and for how long, before closing the connection.
MAX_DISCARD_BYTES = 4 * MAX_BODY_BYTES
DISCARD_SECONDS = 1
LOGGER = logging.getLogger(__name__)


def _log_offset(query: dict) -> int:
    try:
        return int(query.get("offset", ["0"])[0])
    except ValueError:
        return 0


def _clamp(offset: int, size: int) -> int:
    """A usable start for a log read: an offset past the end means the source was replaced or shrank."""
    return offset if 0 <= offset <= size else 0


def _file_span(path: Path, offset: int) -> tuple[int, bytes, int]:
    """(start, up to MAX_LOG_CHUNK bytes from start, total size). Reads only that range, never the whole file."""
    with path.open("rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        start = _clamp(offset, size)
        handle.seek(start)
        return start, handle.read(MAX_LOG_CHUNK), size


def _detach_kwargs() -> dict:
    """Popen options that keep a spawned runner alive when the dashboard's console closes."""
    if os.name == "nt":  # pragma: no cover - Windows only, exercised by the Windows CI job
        return {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def _kept_span(path: Path, offset: int) -> tuple[int, bytes, int] | None:
    """The span of a kept log, or None when it is not there or cannot be read yet."""
    try:
        return _file_span(path, offset) if path.is_file() else None
    except OSError:
        return None


def _bytes_span(data: bytes, offset: int) -> tuple[int, bytes, int]:
    size = len(data)
    start = _clamp(offset, size)
    return start, data[start : start + MAX_LOG_CHUNK], size


# A started review is tracked in memory until its runner accepts or refuses it. Keep the
# most recent launches only; their log files stay on disk after eviction.
LAUNCH_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_LAUNCH_KEEP = 64
_LAUNCHES: dict[str, tuple[Path, subprocess.Popen]] = {}
_LAUNCH_LOCK = threading.Lock()
_RUN_SUMMARY = re.compile(
    r"^Review (?:success|failure|interrupted|incomplete|blocked|skipped|reused|rate_limited) \(exit \d+\)\."
)
# Printed by the runner image after its quota check passes; see image/entrypoint.sh.
_ADMITTED_RE = re.compile(r"^Admitted: \d+/\d+ reviews this hour\.", re.MULTILINE)
CSP = (
    "default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
    "connect-src 'self'; img-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def fmt_dt(moment: datetime | None, tz: tzinfo) -> str:
    if moment is None:
        return ""
    return moment.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S %Z").strip()


# Rows of finished standalone runs per page. The page script uses the same size for a snapshot.
RUN_PAGE_SIZE = 25
_SORT_COLUMNS = {
    "started": "started_at_utc",
    "profile": "profile",
    "repository": "repository",
    "branch": "branch",
    "result": "result",
    "exit": "exit_code",
}
_NUMBER = re.compile(r"-?\d{1,18}", re.ASCII)


@dataclass(frozen=True)
class HistoryView:
    """The part of the history that a live page shows. Only that part is read in full and sent."""

    page: int = 0
    sort: str = "started"
    descending: bool = True
    profile: str = ""
    result: str = ""
    query: str = ""
    anchor: str = ""  # a run to keep in view: its page wins over ``page``
    request: str = ""  # the open saved request, whose attempts are sent in full

    @classmethod
    def from_query(cls, query: dict[str, list[str]]) -> HistoryView:
        def text(name: str) -> str:
            return query.get(name, [""])[0]

        try:
            page = max(0, int(text("page")))
        except ValueError:
            page = 0
        return cls(
            page=page,
            sort=text("sort") if text("sort") in _SORT_COLUMNS else "started",
            descending=text("dir") != "asc",
            profile=text("profile"),
            result=text("result"),
            query=text("q").strip().lower(),
            anchor=text("anchor"),
            request=text("request"),
        )

    def _matches(self, row: dict[str, str]) -> bool:
        if (self.profile and row["profile"] != self.profile) or (self.result and row["result"] != self.result):
            return False
        searched = (row["repository"], row["branch"], row["request_id"], row["profile"])
        return not self.query or self.query in " ".join(searched).lower()

    def _sort_key(self, row: dict[str, str]) -> tuple[int, int, str]:
        value = row[_SORT_COLUMNS[self.sort]]
        if not value:
            return 0, 0, ""
        return (1, int(value), "") if _NUMBER.fullmatch(value) else (2, 0, value.casefold())

    def select(self, rows: list[dict[str, str]]) -> tuple[list[dict[str, str]], dict[str, int]]:
        """One page of these rows, given newest first, and where it sits in the matching history."""
        matching = sorted(filter(self._matches, rows), key=self._sort_key, reverse=self.descending)
        pages = max(1, -(-len(matching) // RUN_PAGE_SIZE))
        page = min(self.page, pages - 1)
        if self.anchor:
            found = (index for index, row in enumerate(matching) if row["request_id"] == self.anchor)
            page = next(found, page * RUN_PAGE_SIZE) // RUN_PAGE_SIZE
        start = page * RUN_PAGE_SIZE
        position = {"page": page, "pages": pages, "start": start, "matching": len(matching), "total": len(rows)}
        return matching[start : start + RUN_PAGE_SIZE], position


def _run_details(state: State, tz: tzinfo) -> Callable[[dict[str, str]], dict]:
    """A function that turns an index row into what the page shows, with its evidence and report state."""
    # Resolve the trusted boundary once per poll. report_file() resolves it for every
    # row, which makes a large history pay the same directory resolution repeatedly.
    try:
        report_root = state.data_dir.resolve()
    except (OSError, RuntimeError):
        report_root = None
    pruned = state.pruned_runs()

    def details(row: dict[str, str]) -> dict:
        report_state = _report_state(_resolved_report_path(state, row["output_path"], report_root))
        return {
            "pruned": sorted(pruned.get(row["request_id"], {})),
            "request_id": row["request_id"],
            "started": fmt_dt(parse_utc_iso(row["started_at_utc"]), tz),
            "finished": fmt_dt(parse_utc_iso(row["finished_at_utc"]), tz),
            "profile": row["profile"],
            "repository": row["repository"],
            "branch": row["branch"],
            "exit_code": row["exit_code"],
            "result": row["result"],
            "evidence": state.read_evidence(row["request_id"]),
            "has_report": report_state != "unavailable",
            "report_inline": report_state == "available",
            "report_oversized": report_state == "oversized",
            "report_path": row["output_path"] if report_state != "unavailable" else "",
        }

    return details


def collect(
    config: Config,
    state: State,
    tz: tzinfo,
    now: float | None = None,
    *,
    docker_context: str | None = None,
    recovery_pool: ThreadPoolExecutor | None = None,
    recover_requests: bool = True,
    view: HistoryView | None = None,
) -> dict:
    """The dashboard's data. With ``view``, history is limited to one page; a snapshot gets all of it."""
    now = time.time() if now is None else now
    running = state.list_running(now, prune_dead=recover_requests)
    running_by_profile = Counter(item.get("profile") for item in running if item.get("status") != "waiting")
    profiles = []
    for prof in config.profiles.values():
        nxt = state.next_slot(prof.name, prof.limit, now)
        profiles.append(
            {
                "name": prof.name,
                "provider": "coderabbit",
                "limit": prof.limit,
                "used": len(state.window_stamps(prof.name, now)),
                "running": running_by_profile.get(prof.name, 0),
                "next_slot": fmt_dt(datetime.fromtimestamp(nxt, UTC), tz) if nxt else None,
                "repos": sorted(r.path for r in config.repos.values() if r.profile == prof.name),
            }
        )

    live = []
    # The index is chronological; show newest first.
    history = [{key: row.get(key, "") for key in RUNS_HEADER} for row in reversed(state.read_runs())]

    # Read run history before request metadata so a just-finished grouped request is visible
    # when its run appears in the history index during the same dashboard poll.
    request_warnings = []
    requests = display_requests(
        request_metadata(
            state,
            docker_context or config.docker_context,
            background=recover_requests,
            recovery_pool=recovery_pool,
            recover=recover_requests,
            on_invalid=request_warnings.append,
        )
    )
    grouped_run_requests = {
        run["id"]: request["id"] for request in requests for run in request["runs"] if run["status"] == "running"
    }
    waiting_by_profile: Counter[str] = Counter()
    for item in sorted(running, key=lambda row: (row["started_epoch"], row.get("request_id", ""))):
        profile = item.get("profile", "")
        status = item.get("status", "running")
        entry = {
            "request_id": item.get("request_id", ""),
            "profile": profile,
            "repository": item.get("repository", ""),
            "branch": item.get("branch", ""),
            "status": status,
            "started": fmt_dt(parse_utc_iso(item.get("started_at_utc")), tz),
            "started_epoch": item["started_epoch"],
        }
        grouped_request_id = grouped_run_requests.get(entry["request_id"])
        if grouped_request_id is not None:
            entry["grouped_request_id"] = grouped_request_id
        if status == "waiting":
            waiting_by_profile[profile] += 1
            entry["queue_position"] = waiting_by_profile[profile]
        live.append(entry)

    details = _run_details(state, tz)
    attempt_request = {run["id"]: request["id"] for request in requests for run in request["runs"]}
    standalone = [row for row in history if row["request_id"] not in attempt_request]
    position = None
    if view is not None:
        standalone, position = view.select(standalone)
    # The page derives each attempt's status from its result, but shows the details of one open request only.
    attempts = {
        row["request_id"]: details(row)
        if view is None or attempt_request[row["request_id"]] == view.request
        else {"request_id": row["request_id"], "result": row["result"]}
        for row in history
        if row["request_id"] in attempt_request
    }
    last_evidence = state.read_evidence(history[0]["request_id"]) if history else None
    counts = Counter(row["result"] for row in history)
    data = {
        "generated": fmt_dt(datetime.fromtimestamp(now, UTC), tz),
        "generated_epoch": now,
        "review_policy": policy.overview(state),
        "profiles": profiles,
        "live": live,
        "runs": [details(row) for row in standalone],
        "attempts": attempts,
        "last_usage": (last_evidence or {}).get("usage_summary"),
        "requests": requests,
        "summary": {
            "total": len(history),
            "success": counts.get("success", 0),
            "failure": counts.get("failure", 0),
            "interrupted": counts.get("interrupted", 0),
            "last_hour": sum(p["used"] for p in profiles),
            "running": len(live),
        },
    }
    if position is not None:
        data["history"] = position
    if request_warnings:
        data["request_warnings"] = request_warnings
    return data


def _json_for_script(data: dict) -> str:
    return json.dumps(data, ensure_ascii=True).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _degraded_data(
    config: Config,
    state: State,
    tz: tzinfo,
    docker_context: str | None,
    recovery_pool: ThreadPoolExecutor | None,
    error: str,
    view: HistoryView,
) -> dict:
    """Keep active review controls available when settings cannot be parsed."""
    data = collect(config, state, tz, docker_context=docker_context, recovery_pool=recovery_pool, view=view)
    data["settings_error"] = f"Dashboard settings could not be read. Fix the settings file: {error}"
    data["profiles"] = []
    data["setup"] = {"ready": False, "root": str(config.root), "profiles": {}}
    return data


_PCT_CSS = "".join(f".p{step}{{width:{step}%}}" for step in range(0, 101, 5))


def render_html(
    data: dict, *, served: bool, nonce: str = "", grouped_actions: bool = False, dashboard_token: str = ""
) -> str:
    return (
        _TEMPLATE.replace("__PCT_CSS__", _PCT_CSS)
        .replace("__SETUP_COMMAND__", escape_html(setup.SETUP_COMMAND))
        .replace("__NEXT_STEP__", escape_html(setup.NEXT_STEP_COMMAND))
        .replace("__NONCE__", nonce)
        .replace("__SERVED__", "true" if served else "false")
        .replace("__GROUPED_ACTIONS__", "true" if grouped_actions else "false")
        .replace("__TOKEN__", dashboard_token)
        .replace("__DATA__", f"JSON.parse({_json_for_script(json.dumps(data))})")
    )


def write_snapshot(config: Config, state: State, tz: tzinfo, path: Path) -> Path:
    data = collect(config, state, tz, recover_requests=False)
    html = render_html(data, served=False)
    ensure_private_dir(path.parent)
    stream = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
    )
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(html)
        restrict(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
    return path


def _setup_text(body: dict, field: str, *, strip: bool = True) -> str:
    value = body.get(field)
    if not isinstance(value, str) or not value.strip() or "\0" in value or value.splitlines() != [value]:
        raise ConfigError(f"Enter a valid {field}.")
    return value.strip() if strip else value


def _request_repo_path(value: str) -> Path:
    """Expand home paths while preserving the explicit relative spelling ./~."""
    return onboard.repository_path(value)


def _is_git_checkout(path: Path) -> bool:
    return path.is_dir() and (path / ".git").exists()


def _contained_checkout(path: Path, root: Path) -> bool:
    return _resolved_contained_checkout(path, root) is not None


def _resolved_contained_checkout(path: Path, root: Path) -> Path | None:
    try:
        resolved_path = contained_path(root.resolve(), path)
        return resolved_path if resolved_path is not None and _is_git_checkout(resolved_path) else None
    except (OSError, RuntimeError):
        return None


def _matches_checkout(path: Path, expected: str) -> bool:
    try:
        return onboard.is_checkout(path.resolve(), expected)
    except (OSError, RuntimeError):
        return False


def _report_state(report: Path | None) -> str:
    if report is None:
        return "unavailable"
    try:
        metadata = report.stat()
        if not stat.S_ISREG(metadata.st_mode):
            return "unavailable"
        return "available" if metadata.st_size <= MAX_REPORT_BYTES else "oversized"
    except OSError:
        return "unavailable"


def _resolved_report_path(state: State, relative: str | None, report_root: Path | None) -> Path | None:
    """Resolve one report under a per-poll trusted root, preserving symlink containment."""
    if not relative or report_root is None:
        return None
    return state.report_file(relative, data_root=report_root)


_MISSING_SETTINGS_ERROR = onboard.MISSING_SETTINGS


def _settings_file_ready(path: Path) -> bool:
    try:
        info = path.stat()
    except FileNotFoundError:
        try:
            path.lstat()
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise ConfigError(f"settings path cannot be inspected: {exc}") from None
        raise ConfigError("settings path is not a regular file") from None
    except OSError as exc:
        raise ConfigError(f"settings path cannot be inspected: {exc}") from None
    if not stat.S_ISREG(info.st_mode):
        raise ConfigError("settings path is not a regular file")
    return True


def _effective_state_dir(config: Config) -> Path:
    """The state folder a settings file selects: its 'state' setting, else the default that _load uses."""
    from fluffle.cli import user_state_dir  # imported here because cli imports this module

    try:
        return (config.state_dir or user_state_dir()).resolve()
    except (OSError, RuntimeError) as exc:
        # A symlink loop makes resolve() raise RuntimeError on Python 3.11. Report it as a settings error.
        raise ConfigError(f"state directory cannot be resolved: {exc}") from None


def make_handler(
    config: Config,
    state: State,
    tz: tzinfo,
    port: int,
    docker_context: str | None = None,
    command_prefix: list[str] | None = None,
    grouped: GroupedReviews | None = None,
    recovery_pool: ThreadPoolExecutor | None = None,
    state_dir_override: Path | None = None,
    settings_loaded: bool = False,
    docker_context_override: bool = False,
    dashboard_token: str | None = None,
):
    dashboard_token = dashboard_token or secrets.token_urlsafe(32)
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    settings_lock = threading.Lock()
    settings_path = config.source_path or config.config_file
    # Baseline is the folder the dashboard already opened. Re-resolving the default here could follow a
    # symlink that was repointed after _load, and the refresh guard would then accept a folder history does not use.
    # With an explicit state directory the default location is never consulted, so there is no baseline.
    startup_state_dir = None if state_dir_override is not None else state.root
    try:
        settings_ready = _settings_file_ready(settings_path)
    except ConfigError:
        settings_ready = False
    # A server that has seen the settings file must not fall back to first-run setup if it disappears.
    # settings_loaded is True when the CLI read the file before this handler was built.
    settings_seen = settings_loaded or settings_ready
    # The Docker context the dashboard started with, taken from the caller's config before any re-read. Without an
    # explicit override, the caller copied it from the settings file, so a changed 'context' setting needs a restart.
    startup_docker_context = config.docker_context

    def ensure_restart_settings_unchanged(current: Config) -> None:
        # Refused changes leave the startup config in place, so history, stop and recovery keep their folder and context.
        if state_dir_override is None and _effective_state_dir(current) != startup_state_dir:
            raise ConfigError("the state directory changed in the settings file; restart the dashboard to apply it")
        if not docker_context_override and current.docker_context != startup_docker_context:
            raise ConfigError("the Docker context changed in the settings file; restart the dashboard to apply it")

    if settings_ready:
        try:
            current = parse_config(settings_path)
            # A re-read that changed a restart-only setting is refused, so the caller's config stays in place.
            ensure_restart_settings_unchanged(current)
            config = current
            if grouped is not None:
                grouped.config = config
        except ConfigError:
            # The dashboard can still show saved requests and stop active work if settings changed after the
            # caller parsed its initial snapshot. The first refresh reports the refusal as settings_error.
            pass

    def valid_token(value: str) -> bool:
        return value.isascii() and hmac.compare_digest(value, dashboard_token)

    class Handler(BaseHTTPRequestHandler):
        server_version = "fluffle"
        sys_version = ""
        # Each connection serves one request (HTTP/1.0) and the page polls instead of streaming, so a socket idle
        # this long is abandoned. Without a timeout, idle loopback connections would hold server threads forever.
        timeout = HANDLER_TIMEOUT_SECONDS

        def log_message(self, fmt: str, *args: object) -> None:  # keep the terminal quiet
            return

        def _send(self, status: int, body: bytes, ctype: str, nonce: str = "") -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", CSP.format(nonce=nonce or "none"))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.headers.get("Host", "") not in allowed_hosts:
                self._send(403, b"forbidden", "text/plain; charset=utf-8")
                return
            path = urlsplit(self.path).path
            query_token = parse_qs(urlsplit(self.path).query).get("token", [""])[0]
            supplied_token = query_token if path in ("/", "/index.html") else self.headers.get("X-Fluffle-Token", "")
            if not valid_token(supplied_token):
                self._send(403, b"forbidden", "text/plain; charset=utf-8")
                return
            if path in ("/", "/index.html"):
                data = self._data(HistoryView())
                nonce = secrets.token_urlsafe(16)
                html = render_html(
                    data,
                    served=True,
                    nonce=nonce,
                    grouped_actions=grouped is not None and bool(command_prefix),
                    dashboard_token=dashboard_token,
                )
                self._send(200, html.encode("utf-8"), "text/html; charset=utf-8", nonce)
            elif path == "/api/data":
                self._json(200, self._data(HistoryView.from_query(parse_qs(urlsplit(self.path).query))))
            elif path.startswith("/report/"):
                self._report(unquote(path[len("/report/") :]))
            elif path.startswith("/api/log/"):
                self._log(unquote(path[len("/api/log/") :]), parse_qs(urlsplit(self.path).query))
            elif path.startswith("/api/launch/"):
                self._launch(unquote(path[len("/api/launch/") :]))
            elif path == "/api/suggest":
                self._suggest(parse_qs(urlsplit(self.path).query).get("repo", [""])[0])
            elif path == "/api/owner-suggest":
                self._owner_suggestion(parse_qs(urlsplit(self.path).query).get("repo", [""])[0])
            elif path == "/api/requests":
                warnings = []
                requests = request_metadata(
                    state,
                    docker_context or config.docker_context,
                    background=True,
                    recovery_pool=recovery_pool,
                    on_invalid=warnings.append,
                )
                payload = {"requests": display_requests(requests)}
                if warnings:
                    payload["warnings"] = warnings
                self._json(200, payload)
            else:
                self._send(404, b"not found", "text/plain; charset=utf-8")

        def _data(self, view: HistoryView) -> dict:
            try:
                current, ready = self._refresh_config_snapshot()
            except ConfigError as exc:
                return _degraded_data(config, state, tz, docker_context, recovery_pool, str(exc), view)
            data = collect(current, state, tz, docker_context=docker_context, recovery_pool=recovery_pool, view=view)
            data["setup"] = {
                "ready": ready,
                "root": str(current.root),
                "profiles": {
                    name: review.format_command([*command_prefix, "login", "--", name]) for name in current.profiles
                }
                if command_prefix
                else {},
            }
            return data

        def _refresh_config(self) -> Config:
            return self._refresh_config_snapshot()[0]

        def _refresh_config_snapshot(self) -> tuple[Config, bool]:
            nonlocal config, settings_ready, settings_seen
            with settings_lock:
                settings_ready = _settings_file_ready(settings_path)
                if settings_ready:
                    settings_seen = True
                    current = parse_config(settings_path)
                    ensure_restart_settings_unchanged(current)
                    config = current
                elif settings_seen:
                    raise ConfigError(_MISSING_SETTINGS_ERROR)
                else:
                    config = Config(settings_path, settings_path.parent.resolve(), {}, {}, source_path=settings_path)
                if grouped is not None:
                    grouped.config = config
                return config, settings_ready

        def _refuse(self, status: int, error: str, length: int) -> None:
            """Answer without using the body, then read it, within limits.

            Closing a socket with unread data resets the connection, and the client can lose the answer.
            """
            self._json(status, {"error": error})
            deadline = time.monotonic() + DISCARD_SECONDS
            self.connection.settimeout(DISCARD_SECONDS)
            remaining = min(length, MAX_DISCARD_BYTES)
            with contextlib.suppress(OSError):
                while remaining > 0 and time.monotonic() < deadline and (chunk := self.rfile.read1(remaining)):
                    remaining -= len(chunk)

        def do_POST(self) -> None:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if self.headers.get("Host", "") not in allowed_hosts:
                self._refuse(403, "forbidden", length)
                return
            if self.headers.get(ACTION_HEADER) != "1":
                self._refuse(403, "missing action header", length)
                return
            if not valid_token(self.headers.get("X-Fluffle-Token", "")):
                self._refuse(403, "forbidden", length)
                return
            origin = self.headers.get("Origin", "")
            expected_origin = f"http://{self.headers.get('Host', '')}"
            if origin != expected_origin or self.headers.get("Sec-Fetch-Site", "") != "same-origin":
                self._refuse(403, "forbidden", length)
                return
            if length < 0:
                # A negative length would make read() wait for end-of-stream and skip the size limit.
                self._json(400, {"error": "bad content length"})
                return
            if length > MAX_BODY_BYTES:
                self._refuse(413, "request too large", length)
                return
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except (UnicodeDecodeError, ValueError):
                self._json(400, {"error": "body must be JSON"})
                return
            if not isinstance(body, dict):
                self._json(400, {"error": "body must be a JSON object"})
                return
            path = urlsplit(self.path).path
            if path == "/api/start":
                self._start(body)
            elif path.startswith("/api/setup/"):
                self._setup(path.removeprefix("/api/setup/"), body)
            elif path == "/api/requests":
                self._group_start(body)
            elif path.startswith("/api/requests/"):
                self._group_action(path[len("/api/requests/") :], body)
            elif path.startswith("/api/stop/"):
                self._stop(unquote(path[len("/api/stop/") :]))
            else:
                self._json(404, {"error": "not found"})

        def _setup(self, action: str, body: dict) -> None:
            nonlocal config, settings_ready, settings_seen
            try:
                if action == "status":
                    self._check_sign_in(body)
                    return
                with settings_lock:
                    settings_ready = _settings_file_ready(settings_path)
                    if settings_ready:
                        settings_seen = True
                        current = parse_config(settings_path)
                        ensure_restart_settings_unchanged(current)
                        config = current
                        if grouped is not None:
                            grouped.config = config
                        write_path = config.config_file
                    elif settings_seen:
                        raise ConfigError(_MISSING_SETTINGS_ERROR)
                    else:
                        write_path = settings_path
                    if action == "root":
                        root = Path(_setup_text(body, "root", strip=False)).expanduser()
                        if not root.is_absolute() or not root.is_dir():
                            raise ConfigError("Choose an existing folder using its absolute path.")
                        root = root.resolve()
                        if str(root).splitlines() != [str(root)]:
                            raise ConfigError("The repository root cannot contain line breaks.")
                        # Existing settings are only accepted, never recreated; first run only creates.
                        updated = onboard.ensure_config_root(write_path, root, create=not settings_ready)
                    elif action == "profile":
                        name = _setup_text(body, "profile")
                        limit = body.get("limit")
                        updated = onboard.add_profile(
                            write_path,
                            name,
                            limit,
                            expected_source=settings_path,
                            expected_target=write_path,
                            validate_config=ensure_restart_settings_unchanged,
                        )
                    elif action == "mapping":
                        repo = _setup_text(body, "repo", strip=False)
                        profile = _setup_text(body, "profile")
                        previous = body.get("previous")
                        if previous is not None and not isinstance(previous, str):
                            raise ConfigError("Check the repository again before saving its mapping.")
                        expected_checkout = body.get("canonical_path")
                        if not isinstance(expected_checkout, str):
                            raise ConfigError("Check the repository again before saving its mapping.")
                        expected_repository = body.get("repository")
                        if "repository" in body and not isinstance(expected_repository, str):
                            raise ConfigError("Check the repository again before saving its mapping.")
                        mapping_repo = repo
                        try:
                            onboard.resolve_repo(config.root, mapping_repo, config_file=config.config_file)
                        except (ValueError, RuntimeError):
                            trimmed_repo = repo.strip()
                            if trimmed_repo == repo:
                                raise
                            onboard.resolve_repo(config.root, trimmed_repo, config_file=config.config_file)
                            mapping_repo = trimmed_repo
                        updated = onboard.set_mapping(
                            write_path,
                            mapping_repo,
                            profile,
                            previous,
                            expected_checkout=expected_checkout,
                            expected_repository=expected_repository,
                            expected_source=settings_path,
                            expected_target=write_path,
                            validate_config=ensure_restart_settings_unchanged,
                        )
                    else:
                        self._json(404, {"error": "Unknown setup action."})
                        return
                    # Every save returns a fresh parse; a writer that changed a restart-only setting after our
                    # check is refused here, so the previous snapshot stays in place.
                    ensure_restart_settings_unchanged(updated)
                    config, settings_ready, settings_seen = updated, True, True
                    if grouped is not None:
                        grouped.config = config
            except (RuntimeError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
                return
            except OSError:
                self._json(500, {"error": "Could not update settings. Check the file permissions and try again."})
                return
            result = {"ok": True}
            if action == "root":
                result["root"] = str(updated.root)
            self._json(200, result)

        def _check_sign_in(self, body: dict) -> None:
            try:
                current = self._refresh_config()
            except ConfigError as exc:
                self._json(500, {"error": f"Could not read current settings: {exc}"})
                return
            try:
                profile = current.profile(_setup_text(body, "profile"))
            except ConfigError as exc:
                self._json(400, {"error": str(exc)})
                return
            try:
                state.ensure_profile(profile.name)
                signed_in, _ = docker.probe_status(docker_context, docker.IMAGE_TAG, state.auth_home(profile.name))
            except (docker.DockerError, OSError, TimeoutError):
                self._json(503, {"error": "Could not check CodeRabbit sign-in. Start Docker and run fluffle setup."})
                return
            self._json(200, {"signed_in": signed_in})

        def _group_start(self, body: dict) -> None:
            if grouped is None or not command_prefix:
                self._json(503, {"error": "grouped reviews are unavailable"})
                return
            repo, profiles = body.get("repo"), body.get("profiles")
            if not isinstance(repo, str) or not repo.strip():
                self._json(400, {"error": "Repository is required."})
                return
            if "\0" in repo:
                self._json(400, {"error": "Repository cannot contain NUL characters."})
                return
            if not isinstance(profiles, list) or not profiles or not all(isinstance(name, str) for name in profiles):
                self._json(400, {"error": "Choose one or more profiles."})
                return
            expected_repository = body.get("expected_repository")
            if expected_repository is not None and not isinstance(expected_repository, str):
                self._json(400, {"error": "Check the saved repository key again before starting."})
                return
            expected_root = body.get("expected_root")
            if expected_root is not None and not isinstance(expected_root, str):
                self._json(400, {"error": "Check the repository root again before starting."})
                return
            if any(
                type(body.get(flag, False)) is not bool for flag in ("local", "include_untracked", "wait", "exact_repo")
            ):
                self._json(400, {"error": "Scope and wait options must be true or false."})
                return
            local = body.get("local", False)
            base = None
            if not local:
                base = body.get("base")
                if not isinstance(base, str) or not base.strip():
                    self._json(400, {"error": "Base revision is required for committed changes."})
                    return
                if "\0" in base:
                    self._json(400, {"error": "Base revision cannot contain NUL characters."})
                    return
                base = base.strip()
            try:
                current = self._refresh_config()
                if expected_root is not None and not _matches_checkout(current.root, expected_root):
                    self._json(
                        400,
                        {
                            "error": "The repository root changed. Edit the repository path to check it under the new root."
                        },
                    )
                    return
                exact_path = None
                exact_expand_failed = False
                try:
                    repo_path = _request_repo_path(repo)
                    exact_path = repo_path if repo_path.is_absolute() else current.root / repo_path
                except RuntimeError:
                    exact_expand_failed = True
                resolved_checkout = (
                    _resolved_contained_checkout(exact_path, current.root) if exact_path is not None else None
                )
                exact_checkout = resolved_checkout is not None
                if body.get("exact_repo"):
                    expected_checkout = body.get("expected_checkout")
                    if not isinstance(expected_checkout, str):
                        self._json(400, {"error": "Check the repository path again before starting."})
                        return
                    if resolved_checkout is None or not onboard.is_checkout(resolved_checkout, expected_checkout):
                        self._json(
                            400,
                            {
                                "error": "The selected checkout changed or no longer exists. Check the repository path again."
                            },
                        )
                        return
                    if expected_repository is None:
                        expected_repository = onboard.repository_key(current, resolved_checkout)
                if repo != repo.strip() and not exact_checkout:
                    trimmed_repo = repo.strip()
                    try:
                        trimmed_path = _request_repo_path(trimmed_repo)
                        trimmed_path = trimmed_path if trimmed_path.is_absolute() else current.root / trimmed_path
                    except RuntimeError:
                        if exact_expand_failed:
                            raise
                    else:
                        if _contained_checkout(trimmed_path, current.root):
                            repo = trimmed_repo
                        elif exact_expand_failed:
                            raise RuntimeError("home directory could not be resolved")
                elif exact_expand_failed:
                    raise RuntimeError("home directory could not be resolved")
            except ConfigError as exc:
                self._json(500, {"error": f"Could not read current settings: {exc}"})
                return
            except RuntimeError:
                self._json(400, {"error": "The home directory in the repository path could not be resolved."})
                return
            try:
                request, runs = grouped.create(
                    repo,
                    profiles,
                    base=base,
                    local=local,
                    include_untracked=body.get("include_untracked", False),
                    config=current,
                    **({"expected_repository": expected_repository} if expected_repository is not None else {}),
                    **(
                        {"expected_checkout": str(body["expected_checkout"])}
                        if body.get("exact_repo") and exact_path
                        else {}
                    ),
                )
            except ConfigError as exc:
                self._json(400, {"error": str(exc)})
                return
            except OSError:
                self._json(500, {"error": "Could not save the review request. Check available space and permissions."})
                return
            if self._group_execute(grouped, request["id"], runs, body.get("wait", False)):
                public = display_requests([{**request, "runs": runs}])[0]
                self._json(202, {"request": {k: v for k, v in public.items() if k != "runs"}, "runs": public["runs"]})

        def _group_action(self, tail: str, body: dict) -> None:
            if grouped is None or not command_prefix:
                self._json(503, {"error": "Grouped reviews are unavailable."})
                return
            request_id, _, action_path = tail.partition("/")
            action, separator, run_id = action_path.partition("/")
            try:
                if action == "add" and not separator:
                    profile = body.get("profile")
                    if not isinstance(profile, str) or not profile.strip():
                        self._json(400, {"error": "Choose a profile."})
                        return
                    current = self._current_settings_or_reply()
                    if current is None:
                        return
                    # The worker's command uses the ID from the saved record, never the text from the URL.
                    request_id = grouped.store.read(request_id)["id"]
                    runs = grouped.add(request_id, profile.strip(), config=current)
                elif action == "retry" and run_id:
                    if self._current_settings_or_reply() is None:
                        return
                    request_id = grouped.store.read(request_id)["id"]
                    runs = grouped.retry(request_id, run_id)
                elif action == "stop" and (not separator or run_id):
                    self._json(200, grouped.stop(request_id, run_id or None))
                    return
                else:
                    self._json(404, {"error": "not found"})
                    return
            except ConfigError as exc:
                self._json(400, {"error": str(exc)})
                return
            except OSError:
                self._json(500, {"error": "Could not save the review request. Check available space and permissions."})
                return
            if self._group_execute(grouped, request_id, runs, False):
                self._json(202, {"runs": display_requests([{"runs": runs}])[0]["runs"]})

        def _current_settings_or_reply(self) -> Config | None:
            try:
                return self._refresh_config()
            except ConfigError as exc:
                self._json(500, {"error": f"Could not read current settings: {exc}"})
                return None

        def _group_execute(self, manager: GroupedReviews, request_id: str, runs: list[dict], wait: bool) -> bool:
            argv = [*command_prefix, "request", "_execute", request_id, *(run["id"] for run in runs), "--await-launch"]
            if wait:
                argv.append("--wait")
            run_ids = {run["id"] for run in runs}

            def handoff(worker_pid: int) -> None:
                manager.store.transfer_launch(request_id, run_ids, worker_pid)

            def finished(returncode: int, log_path: Path, worker_pid: int) -> None:
                if returncode:
                    settle_worker_failure(
                        state,
                        manager.store,
                        request_id,
                        run_ids,
                        _launch_reason(_launch_text(log_path)),
                        worker_pid,
                        docker_context,
                    )

            try:
                with state.transition():
                    spawn(argv, state.root / "launches", on_start=handoff, on_exit=finished)
            except (OSError, RuntimeError):
                message = "Could not launch the review worker. Retry the attempt."
                try:
                    settle_worker_failure(state, manager.store, request_id, run_ids, message)
                except OSError as exc:
                    LOGGER.error("saved grouped request %s; worker recovery failed: %s", request_id, exc)
                    retry_worker_failure_settlement(
                        state, request_id, run_ids, message, docker_context, recovery_pool=recovery_pool
                    )
                    self._json(
                        500,
                        {
                            "error": "The request was saved, but worker recovery could not be confirmed.",
                            "request_id": request_id,
                            "saved": True,
                        },
                    )
                    return False
                self._json(500, {"error": message, "request_id": request_id, "saved": True})
                return False
            return True

        def _start(self, body: dict) -> None:
            """Start one review without waiting for the profile's local hourly target."""
            repo = body.get("repo")
            profile = body.get("profile") or None
            fallback_profile = body.get("fallback_profile")
            fallback_checkout = body.get("fallback_checkout")
            expected_checkout = body.get("expected_checkout")
            exact_repo = body.get("exact_repo", False)
            expected_root = body.get("expected_root")
            review_args = body.get("review_args", [])
            if not isinstance(repo, str) or not repo.strip():
                self._json(400, {"error": "repo is required"})
                return
            if "\0" in repo:
                self._json(400, {"error": "Repository cannot contain NUL characters."})
                return
            if profile is not None and not isinstance(profile, str):
                self._json(400, {"error": "profile must be a name"})
                return
            if fallback_profile is not None and not isinstance(fallback_profile, str):
                self._json(400, {"error": "fallback_profile must be a name"})
                return
            if fallback_checkout is not None and not isinstance(fallback_checkout, str):
                self._json(400, {"error": "fallback_checkout must be a path"})
                return
            if expected_checkout is not None and not isinstance(expected_checkout, str):
                self._json(400, {"error": "expected_checkout must be a path"})
                return
            if not isinstance(exact_repo, bool):
                self._json(400, {"error": "exact_repo must be a boolean"})
                return
            if (
                not isinstance(review_args, list)
                or len(review_args) > 32
                or not all(isinstance(arg, str) for arg in review_args)
                or review.safe_replay_args(review_args) != review_args
            ):
                self._json(400, {"error": "Review scope contains unsupported options."})
                return
            if expected_root is not None and not isinstance(expected_root, str):
                self._json(400, {"error": "expected_root must be a path"})
                return
            # A relative path is taken from the configured root; an absolute one must sit inside it.
            try:
                current = self._refresh_config()
            except ConfigError as exc:
                self._json(500, {"error": f"Could not read current settings: {exc}"})
                return
            if expected_root is not None and not _matches_checkout(current.root, expected_root):
                self._json(400, {"error": "The repository root changed. Check the checkout again before starting."})
                return
            try:
                path = _request_repo_path(repo)
            except RuntimeError:
                if exact_repo or repo == repo.strip():
                    self._json(400, {"error": "The home directory in the repository path could not be resolved."})
                    return
                try:
                    path = _request_repo_path(repo.strip())
                except RuntimeError:
                    self._json(400, {"error": "The home directory in the repository path could not be resolved."})
                    return
            if not path.is_absolute():
                path = current.root / path
            resolved_path = _resolved_contained_checkout(path, current.root)
            if resolved_path is None and repo != repo.strip() and not exact_repo:
                try:
                    trimmed_path = _request_repo_path(repo.strip())
                except RuntimeError:
                    trimmed_path = None
                if trimmed_path is not None:
                    if not trimmed_path.is_absolute():
                        trimmed_path = current.root / trimmed_path
                    trimmed_resolved_path = _resolved_contained_checkout(trimmed_path, current.root)
                    if trimmed_resolved_path is not None:
                        path = trimmed_path
                        resolved_path = trimmed_resolved_path
            try:
                if resolved_path is None:
                    if exact_repo:
                        self._json(400, {"error": "The saved checkout no longer exists. Choose a checkout again."})
                        return
                    if contained_path(current.root.resolve(), path) is None:
                        raise ConfigError(f"repository must be inside the configured root: {current.root}")
                    resolved_path = path.resolve()
                if exact_repo and expected_checkout is None:
                    # A saved key can name a different checkout under a new root, so an exact rerun must
                    # carry the checkout the person confirmed.
                    self._json(400, {"error": "Check the repository path again before starting."})
                    return
                if expected_checkout is not None and not onboard.is_checkout(resolved_path, expected_checkout):
                    self._json(400, {"error": "The selected checkout changed. Check the repository path again."})
                    return
                if profile is None and fallback_profile:
                    relative = onboard.repository_key(current, resolved_path)
                    if (
                        relative not in current.repos
                        and fallback_checkout is not None
                        and onboard.is_checkout(resolved_path, fallback_checkout)
                    ):
                        profile = fallback_profile
                sel = review.select_repo(current, str(resolved_path), profile)
            except (ConfigError, RuntimeError, ValueError) as exc:
                self._json(400, {"error": str(exc)})
                return
            if not command_prefix:
                self._json(500, {"error": "the server was not started with a launch command"})
                return
            argv = [*command_prefix, "review", f"--profile={sel.profile}", str(sel.repo), *review_args]
            launch = spawn(argv, state.root / "launches")
            self._json(200, {"ok": True, "profile": sel.profile, "repo": sel.rel, "launch": launch})

        def _stop(self, request_id: str) -> None:
            """Stop a review in progress. A running container is stopped; a queued one is interrupted."""
            valid_id = REQUEST_ID_RE.fullmatch(request_id) is not None
            if valid_id and grouped is not None:
                attempt = grouped.stop_run(request_id)
                if attempt is not None:
                    self._json(200, {"ok": True, "attempt": attempt})
                    return
            info = state.running_info(request_id) if valid_id else None
            if info is None or info.get("request_id") != request_id:
                self._json(404, {"error": "that review is not in progress"})
                return
            request_id = info["request_id"]  # Docker gets the ID that the runner recorded, not the text from the URL.
            if info.get("status") == "waiting" and state.stop_queued(request_id):
                # The waiting runner checks for this marker and cleans up itself, on every platform.
                self._json(200, {"ok": True, "cancel_requested": "queued review"})
                return
            # Not queued any more (it started between the read above and the stop): stop the container.
            if not review.stop_running(state, docker_context, request_id):
                # Docker has not confirmed the stop (the container may not be registered yet). Do not
                # report it stopped; the person can press Stop again.
                self._json(409, {"error": "Docker has not confirmed the stop yet. Try Stop again in a moment."})
                return
            self._json(200, {"ok": True, "stopped": "container"})

        def _log(self, request_id: str, query: dict) -> None:
            """Return the live output of a running review from ``offset`` (bytes) onward.

            Sources, in order: the log file the runner writes (reviews started by this version),
            then ``docker logs`` for a container from before that (if the server knows its context).
            A waiting review has no output yet, so it gets 409 and the client keeps polling.
            A review that has ended still gets its kept log, so the last bytes (a final error)
            can be read; the response sets ``done`` once the client has every byte.
            Anything else is 404: the review has no log at all.
            """
            if not REQUEST_ID_RE.match(request_id):
                self._json(404, {"error": "not found"})
                return
            info = state.running_info(request_id)
            if info is not None and info.get("status") == "waiting":
                self._json(409, {"status": "waiting"})
                return
            offset = _log_offset(query)
            finished = False
            span = None
            try:
                live = state.running_log(request_id)
                if live.is_file():
                    span = _file_span(live, offset)
                elif info is not None and info.get("provider") != "pr-agent":
                    data = docker.container_logs(docker_context, f"fluffle-{request_id}")
                    span = _bytes_span(data, offset) if data is not None else None
                else:
                    # The review has ended. Its log is kept for a while, so its last bytes can still be read.
                    finished = True
                    span = _kept_span(state.retained_log(request_id), offset)
            except OSError:
                span = None
            if span is None and info is None:
                # The live log can be moved to logs/ between the check above and the read. Its entry is
                # already gone at that point, so the kept copy is the one to read.
                finished = True
                span = _kept_span(state.retained_log(request_id), offset)
            if span is None:
                if info is not None:
                    # Still running, but its output is not readable yet; keep the client polling.
                    self._json(409, {"status": "starting"})
                    return
                self._json(404, {"error": "no live log for this review"})
                return
            start, raw, size = span
            chunk = raw
            if start + len(chunk) < size and b"\n" in chunk:
                chunk = chunk[: chunk.rfind(b"\n") + 1]  # stop at a line end unless we are at the end
            end = start + len(chunk)
            done = finished and end >= size
            self._json(200, {"text": chunk.decode("utf-8", "replace"), "offset": end, "done": done})

        def _launch(self, launch_id: str) -> None:
            """Report whether a started review has been accepted or refused by its runner.

            The start endpoint only knows that a child process was spawned. The runner itself
            can still refuse a launch, so the page polls this until the
            outcome is known instead of claiming the review started.
            """
            if not LAUNCH_ID_RE.match(launch_id):
                self._json(404, {"error": "not found"})
                return
            with _LAUNCH_LOCK:
                entry = _LAUNCHES.get(launch_id)
            if entry is None:
                self._json(404, {"error": "not found"})
                return
            log_path, proc = entry
            rc = proc.poll()
            text = _launch_text(log_path)
            # The child uses the launch ID for its review logs. Either sink may fail,
            # so check both even if the review finished before the first poll.
            review_logs = (state.running_log(launch_id), state.retained_log(launch_id))
            admitted = bool(_ADMITTED_RE.search(text)) or any(_ADMITTED_RE.search(_launch_text(p)) for p in review_logs)
            if rc is None:
                if admitted:
                    self._json(200, {"status": "accepted", "request_id": launch_id})
                else:
                    self._json(200, {"status": "starting"})
                return
            if not admitted:
                self._json(200, {"status": "refused", "error": _launch_reason(text)})
                return
            self._json(
                200,
                {
                    "status": "finished",
                    "ok": rc == 0,
                    "error": "" if rc == 0 else _launch_reason(text),
                },
            )

        def _suggest(self, repo_text: str) -> None:
            """Which profile a typed repository path should use, so the page can pre-select it.

            The suggestion is a default only. The user can change it before starting.
            """
            try:
                current = self._refresh_config()
            except ConfigError as exc:
                self._json(500, {"error": f"Could not read current settings: {exc}"})
                return
            selected_text = repo_text or "."
            try:
                repo = onboard.resolve_repo(current.root, selected_text, config_file=current.config_file)
            except OSError:
                self._json(200, {"profile": None, "reason": "Could not read this checkout.", "valid": False})
                return
            except (ValueError, RuntimeError) as exc:
                trimmed_text = repo_text.strip()
                if not repo_text or trimmed_text == repo_text:
                    self._json(200, {"profile": None, "reason": str(exc), "valid": False})
                    return
                try:
                    repo = onboard.resolve_repo(current.root, trimmed_text, config_file=current.config_file)
                except OSError:
                    self._json(200, {"profile": None, "reason": "Could not read this checkout.", "valid": False})
                    return
                except (ValueError, RuntimeError):
                    self._json(200, {"profile": None, "reason": str(exc), "valid": False})
                    return
            rel = onboard.repository_key(current, repo)
            mapped = current.repos.get(rel)
            try:
                safe_repository_key(rel)
                valid_key = True
            except ConfigError:
                valid_key = False
            representable = valid_key and rel.strip() == rel and "\\" not in rel and rel.splitlines() == [rel]
            mapping_eligible = rel != "." and representable
            canonical_path = str(repo)
            request_eligible = (rel == "." or representable) and canonical_path.splitlines() == [canonical_path]
            data = {
                "repository": rel,
                "root": str(current.root),
                "canonical_path": canonical_path,
                # A request saved with another spelling of this folder still means this checkout.
                "same_checkout": onboard.names_checkout(current.root, selected_text, repo),
                "mapping_eligible": mapping_eligible,
                "request_eligible": request_eligible,
                "request_reason": ""
                if request_eligible
                else "This checkout path cannot be represented as a saved request.",
                "mapping_reason": "This checkout is the configured root and cannot be mapped."
                if rel == "."
                else "This checkout path cannot be stored in the settings file."
                if not mapping_eligible
                else "",
                "mapping": mapped.profile if mapped else None,
                "profile": None,
                "valid": True,
            }
            if mapped is not None:
                self._json(200, {**data, "profile": mapped.profile, "reason": "Already mapped."})
                return
            self._json(200, {**data, "reason": "No default reviewer. Choose a profile."})

        def _owner_suggestion(self, repo_text: str) -> None:
            """Look up an optional owner profile separately from checkout validation."""
            try:
                current = self._refresh_config()
            except ConfigError as exc:
                self._json(500, {"error": f"Could not read current settings: {exc}"})
                return
            try:
                repo = onboard.resolve_repo(current.root, repo_text or ".", config_file=current.config_file)
            except OSError:
                self._json(200, {"profile": None, "reason": "Could not read this checkout.", "valid": False})
                return
            except (ValueError, RuntimeError) as exc:
                self._json(200, {"profile": None, "reason": str(exc), "valid": False})
                return
            rel = onboard.repository_key(current, repo)
            mapped = current.repos.get(rel)
            if mapped is not None:
                self._json(
                    200,
                    {
                        "profile": mapped.profile,
                        "mapping": mapped.profile,
                        "valid": True,
                        "repository": rel,
                        "canonical_path": str(repo),
                    },
                )
                return
            slug = onboard.origin_slug(repo)
            if slug is None:
                other = onboard.other_origin(repo)
                self._json(
                    200,
                    {
                        "profile": None,
                        "reason": f"The origin is {other.place}. Only GitHub owners are matched. Choose a profile."
                        if other
                        else "No GitHub origin that Fluffle can match. Choose a profile.",
                        "valid": True,
                        "repository": rel,
                        "canonical_path": str(repo),
                    },
                )
                return
            owner = slug[0]
            try:
                identity = onboard.cached_identity()
            except onboard.GhError as exc:
                self._json(
                    200,
                    {
                        "profile": None,
                        "reason": f"{exc} Choose a profile.",
                        "valid": True,
                        "repository": rel,
                        "canonical_path": str(repo),
                    },
                )
                return
            relation = onboard.owner_relation(owner, identity)
            if relation is None:
                self._json(
                    200,
                    {
                        "profile": None,
                        "reason": f"GitHub owner '{owner}' is not your account. Choose a profile.",
                        "valid": True,
                        "repository": rel,
                        "canonical_path": str(repo),
                    },
                )
                return
            exists = owner in current.profiles
            reason = f"GitHub owner '{owner}' is {relation}."
            if not exists:
                reason += f" Create a profile for '{owner}' in Provider setup or select an existing one."
            self._json(
                200,
                {
                    "profile": owner if exists else None,
                    "reason": reason,
                    "valid": True,
                    "repository": rel,
                    "canonical_path": str(repo),
                },
            )

        def _json(self, status: int, payload: dict) -> None:
            self._send(status, json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8")

        def _report(self, request_id: str) -> None:
            if not REQUEST_ID_RE.match(request_id):
                self._send(404, b"not found", "text/plain; charset=utf-8")
                return
            row = state.find_run(request_id)
            report = state.report_file(row.get("output_path") if row else None)
            if report is None and "report" in state.pruned_runs().get(request_id, {}):
                self._send(404, b"report was pruned", "text/plain; charset=utf-8")
                return
            if report is None or report.stat().st_size > MAX_REPORT_BYTES:
                self._send(404, b"report not available", "text/plain; charset=utf-8")
                return
            self._send(200, report.read_bytes(), "text/plain; charset=utf-8")

    return Handler


def serve(
    config: Config,
    state: State,
    tz: tzinfo,
    port: int,
    docker_context: str | None = None,
    command_prefix: list[str] | None = None,
    grouped: GroupedReviews | None = None,
    state_dir_override: Path | None = None,
    settings_loaded: bool = False,
    docker_context_override: bool = False,
) -> ThreadingHTTPServer:
    """Bind to loopback only. Call serve_forever() on the result."""
    recovery_pool = (
        ThreadPoolExecutor(max_workers=4, thread_name_prefix="fluffle-recovery") if grouped is not None else None
    )
    dashboard_token = secrets.token_urlsafe(32)
    try:
        if grouped is not None:
            # Recover in the background so the port binds at once, even when Docker is slow.
            request_metadata(
                state, docker_context or config.docker_context, background=True, recovery_pool=recovery_pool
            )
        server = DashboardHTTPServer(
            ("127.0.0.1", port),
            make_handler(
                config,
                state,
                tz,
                port,
                docker_context=docker_context,
                command_prefix=command_prefix,
                grouped=grouped,
                recovery_pool=recovery_pool,
                state_dir_override=state_dir_override,
                settings_loaded=settings_loaded,
                docker_context_override=docker_context_override,
                dashboard_token=dashboard_token,
            ),
            recovery_pool=recovery_pool,
        )
        server.dashboard_token = dashboard_token
        return server
    except BaseException:
        if recovery_pool is not None:
            recovery_pool.shutdown(wait=False, cancel_futures=True)
        raise


class DashboardHTTPServer(ThreadingHTTPServer):
    """Own dashboard recovery workers so queued checks can be cancelled on shutdown."""

    def __init__(self, address, handler, *, recovery_pool: ThreadPoolExecutor | None):
        super().__init__(address, handler)
        self.recovery_pool = recovery_pool

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            if self.recovery_pool is not None:
                self.recovery_pool.shutdown(wait=False, cancel_futures=True)


def _remember_launch(launch_id: str, log_path: Path, proc: subprocess.Popen) -> None:
    """Track one spawned review so the page can ask whether its runner accepted it."""
    with _LAUNCH_LOCK:
        _LAUNCHES[launch_id] = (log_path, proc)
        while len(_LAUNCHES) > _LAUNCH_KEEP:
            del _LAUNCHES[next(iter(_LAUNCHES))]


_RECOVERY_LOCK = threading.Lock()
_RECOVERING: set[str] = set()
# Few workers: each check may wait on `ps` or Docker, and attempts are checked again on the next poll.
_RECOVERY_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="fluffle-recovery")


def _recover_in_background(
    state: State,
    request_id: str,
    run: dict,
    context: str | None,
    recovery_pool: ThreadPoolExecutor | None,
) -> None:
    """Settle one abandoned attempt off the request path, at most one check per attempt at a time."""
    with _RECOVERY_LOCK:
        if run["id"] in _RECOVERING:
            return
        _RECOVERING.add(run["id"])

    def work() -> None:
        try:
            if abandoned_run(run) or terminal_cleanup_pending(run):
                settle_abandoned(state, RequestStore(state), request_id, run, context, recovery_history(state))
        except Exception as exc:
            with contextlib.suppress(OSError, ValueError):
                print(f"warning: could not recover attempt {run['id']}: {exc}", file=sys.stderr)
        finally:
            with _RECOVERY_LOCK:
                _RECOVERING.discard(run["id"])

    try:
        pool = recovery_pool or _RECOVERY_POOL
        future = pool.submit(work)
        future.add_done_callback(lambda done: _forget_cancelled_recovery(done, run["id"]))
    except RuntimeError:
        # The pool is shutting down; release the reservation so a later poll can try again.
        with _RECOVERY_LOCK:
            _RECOVERING.discard(run["id"])


def _forget_cancelled_recovery(future, run_id: str) -> None:
    if future.cancelled():
        with _RECOVERY_LOCK:
            _RECOVERING.discard(run_id)


def request_metadata(
    state: State,
    context: str | None = None,
    *,
    background: bool = False,
    recovery_pool: ThreadPoolExecutor | None = None,
    recover: bool = True,
    on_invalid: Callable[[str], None] | None = None,
) -> list[dict]:
    """Return grouped requests and settle attempts with a dead launch or worker.

    With ``background``, Docker cleanup runs in a worker thread and the saved status is returned
    meanwhile, so a slow daemon cannot stall dashboard polling.
    """
    store = RequestStore(state, migrate=recover)
    requests = []
    for request in store.list(on_invalid=on_invalid if on_invalid is not None else (lambda _warning: None)):
        runs = []
        for run in store.runs(request["id"]):
            if recover:
                if background:
                    # Liveness probes can be slow, so owned attempts are checked off the request path.
                    if attempt_owner(run) is not None or terminal_cleanup_pending(run):
                        _recover_in_background(state, request["id"], run, context, recovery_pool)
                elif abandoned_run(run) or terminal_cleanup_pending(run):
                    run = settle_abandoned(state, store, request["id"], run, context, recovery_history(state))
            if recover and (
                run["status"] in {"complete", "skipped", "failure", "stopped", "refused"}
                and run.get("docker_cleanup_confirmed") is True
            ):
                docker.release_target(
                    docker.target_from_run(run) or docker.target_for_attempt(state.root, request["id"], run["id"])
                )
            if state.retained_log(run["id"]).is_file():
                run = {**run, "has_log": True}
            runs.append(run)
        requests.append({**request, "runs": runs})
    return requests


def display_requests(requests: list[dict]) -> list[dict]:
    """Limit request data sent to the dashboard to fields used by its display and actions."""
    request_fields = ("id", "repository", "base", "head", "local", "patch_sha256", "input_expired_at")
    run_fields = ("id", "profile", "provider", "status", "reason", "has_log", "retry_of")
    return [
        {
            **{key: request[key] for key in request_fields if key in request},
            "runs": [
                {
                    "provider": "coderabbit",  # Records from before the provider was saved are CodeRabbit's.
                    **{key: run[key] for key in run_fields if key in run},
                    "retryable": run.get("status") not in {"pending", "running"} and not terminal_cleanup_pending(run),
                }
                for run in request["runs"]
            ],
        }
        for request in requests
    ]


def settle_worker_failure(
    state: State,
    store: RequestStore,
    request_id: str,
    run_ids: set[str],
    reason: str,
    worker_pid: int | None = None,
    context: str | None = None,
) -> None:
    """Settle only attempts owned by the exiting worker or the failed launcher."""
    history = recovery_history(state)
    for run in store.runs(request_id):
        if run["id"] not in run_ids:
            continue
        owner = attempt_owner(run)
        pending = run["status"] == "pending" and owner in {None, worker_pid or os.getpid()}
        claimed = run["status"] == "running" and worker_pid is not None and owner == worker_pid
        if pending or claimed:
            settle_abandoned(state, store, request_id, run, context, history, reason)


def retry_worker_failure_settlement(
    state: State,
    request_id: str,
    run_ids: set[str],
    reason: str,
    context: str | None = None,
    delay: float = 0.25,
    recovery_pool: ThreadPoolExecutor | None = None,
) -> None:
    """Retry settlement off-request, rereading each run and preserving its current ownership."""
    with _RECOVERY_LOCK:
        blocked = run_ids & _RECOVERING
        reserved = run_ids - _RECOVERING
        _RECOVERING.update(reserved)
    if blocked:
        timer = threading.Timer(
            delay,
            retry_worker_failure_settlement,
            args=(state, request_id, blocked, reason, context, min(delay * 2, 30.0), recovery_pool),
        )
        timer.daemon = True
        timer.start()
    if not reserved:
        return

    def submit_retry(delay: float) -> None:
        try:
            future = (recovery_pool or _RECOVERY_POOL).submit(work, delay)
            future.add_done_callback(lambda done: _forget_cancelled_reservation(done, reserved))
        except RuntimeError:
            with _RECOVERY_LOCK:
                _RECOVERING.difference_update(reserved)

    def work(delay: float = 0.25) -> None:
        retry_scheduled = False
        try:
            settle_worker_failure(state, RequestStore(state), request_id, reserved, reason, context=context)
        except Exception as exc:
            with contextlib.suppress(OSError, ValueError):
                print(f"warning: could not settle saved request {request_id}: {exc}; retrying", file=sys.stderr)
            timer = threading.Timer(delay, submit_retry, args=(min(delay * 2, 30.0),))
            timer.daemon = True
            timer.start()
            retry_scheduled = True
        finally:
            if not retry_scheduled:
                with _RECOVERY_LOCK:
                    _RECOVERING.difference_update(reserved)

    try:
        future = (recovery_pool or _RECOVERY_POOL).submit(work)
        future.add_done_callback(lambda done: _forget_cancelled_reservation(done, reserved))
    except RuntimeError:
        with _RECOVERY_LOCK:
            _RECOVERING.difference_update(reserved)


def _forget_cancelled_reservation(future, run_ids: set[str]) -> None:
    if future.cancelled():
        with _RECOVERY_LOCK:
            _RECOVERING.difference_update(run_ids)


def _launch_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _launch_reason(text: str) -> str:
    """The runner's own explanation, skipping its closing success/failure summary."""
    lines = [line for raw in text.splitlines() if (line := raw.strip()) and not line.startswith("Saved review: ")]
    if not lines:
        return "the review runner failed without a message"
    if _RUN_SUMMARY.match(lines[-1]) and len(lines) > 1:
        return lines[-2]
    return lines[-1]


def _prune_launch_logs(log_dir: Path) -> None:
    """Delete launch logs older than the retention window, including those left by earlier dashboard sessions.

    A launch that is still writing keeps its file fresh, and a launch this server tracks is never removed.
    """
    cutoff = time.time() - RETAINED_LOG_SECONDS
    with _LAUNCH_LOCK:
        tracked = {path for path, _proc in _LAUNCHES.values()}
    for path in log_dir.glob("*.log"):
        if path in tracked:
            continue
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
        except OSError as exc:
            print(f"warning: could not remove old launch log {path.name}: {exc}", file=sys.stderr)


def spawn(
    argv: list[str],
    log_dir: Path,
    *,
    on_start: Callable[[int], None] | None = None,
    on_exit: Callable[[int, Path, int], None] | None = None,
) -> str:
    """Start a review command detached from this server, logging its output to a file.

    The review process records its own result in the run index, so nothing waits on it here.
    Return the launch id, which the page polls until the runner accepts or refuses it.
    """
    ensure_private_dir(log_dir)
    _prune_launch_logs(log_dir)
    stamp = make_request_id()
    log_path = log_dir / f"{stamp}.log"
    # Owner-only from the moment it exists: the runner may write diagnostics before it restricts the state folder.
    log = os.fdopen(os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb")
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE if on_start is not None else subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            env={**os.environ, DASHBOARD_REQUEST_ID_ENV: stamp},
            **_detach_kwargs(),
        )
    finally:
        log.close()

    def reap() -> None:
        returncode = proc.wait()
        if on_exit is not None:
            on_exit(returncode, log_path, proc.pid)

    _remember_launch(stamp, log_path, proc)
    if on_start is None:
        threading.Thread(target=reap, daemon=True).start()
        return stamp
    # EOF before this byte means the dashboard died or failed before it handed off ownership.
    # Closing the permit on any error lets the waiting worker exit instead of blocking forever.
    with proc.stdin as permit:  # type: ignore[union-attr]
        threading.Thread(target=reap, daemon=True).start()
        on_start(proc.pid)
        permit.write(b"1")
    return stamp


_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>Fluffle</title>
<style nonce="__NONCE__">
:root{--bg:#eef1f2;--panel:#fff;--ink:#14232b;--muted:#566670;--line:#cdd6da;--ok:#17653a;--ok-bg:#dff3e6;--bad:#a8281f;--bad-bg:#fbe1de;--warn:#8a4b00;--warn-bg:#fdebd0;--accent:#0a6b66;--on-accent:#fff;--accent-soft:#d9efed;--track:#dbe3e6;--live:#0a6b66;--rail:#12272f;--rail-ink:#d3e3e0;--rail-mark:#7fe0d6;--shadow:none;--mono:ui-monospace,"SF Mono","Cascadia Code",Menlo,Consolas,monospace}
@media (prefers-color-scheme: dark){:root:not([data-theme="light"]){--bg:#0d1a20;--panel:#14262e;--ink:#e4edf0;--muted:#97aab3;--line:#2a404a;--ok:#6fdc9b;--ok-bg:#17372a;--bad:#ff9e94;--bad-bg:#43201d;--warn:#f2b35e;--warn-bg:#3d2d12;--accent:#5fd0c8;--on-accent:#062321;--accent-soft:#173b3b;--track:#2a404a;--live:#5fd0c8;--rail:#091318}}
:root[data-theme="dark"]{--bg:#0d1a20;--panel:#14262e;--ink:#e4edf0;--muted:#97aab3;--line:#2a404a;--ok:#6fdc9b;--ok-bg:#17372a;--bad:#ff9e94;--bad-bg:#43201d;--warn:#f2b35e;--warn-bg:#3d2d12;--accent:#5fd0c8;--on-accent:#062321;--accent-soft:#173b3b;--track:#2a404a;--live:#5fd0c8;--rail:#091318}
*{box-sizing:border-box}
html,body{min-height:100%}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 "Avenir Next","Segoe UI Variable","Segoe UI",system-ui,sans-serif;font-variant-numeric:tabular-nums}
::selection{background:var(--accent-soft);color:var(--ink)}
a{color:var(--accent);text-underline-offset:.18em}
:focus-visible{outline:3px solid var(--accent);outline-offset:2px;border-radius:3px}
code,pre,.mono{font-family:var(--mono)}
.skip-link{position:absolute;left:8px;top:-60px;z-index:20;background:var(--panel);color:var(--accent);padding:10px 14px;border:1px solid var(--accent);border-radius:6px}
.skip-link:focus{top:8px}
.shell{display:grid;grid-template-columns:208px minmax(0,1fr);min-height:100vh}
.rail{background:var(--rail);color:var(--rail-ink);padding:20px 12px;display:flex;flex-direction:column;gap:4px;position:sticky;top:0;height:100vh;z-index:5}
.rail-top{display:flex;align-items:center;justify-content:space-between;gap:8px}
.brand{font-weight:800;font-size:20px;letter-spacing:-.03em;padding:0 10px 18px;color:#fff}.brand i{font-style:normal;color:var(--rail-mark)}
.nav-links{display:flex;flex-direction:column;gap:4px}
.nav-links a{color:inherit;text-decoration:none;padding:9px 10px;border-radius:6px;border-left:3px solid transparent;min-height:40px;display:flex;align-items:center}
.nav-links a:hover{background:#ffffff12;color:#fff}
.nav-links a[aria-current=page]{background:#ffffff1c;border-left-color:var(--rail-mark);color:#fff;font-weight:650}
.rail :focus-visible{outline-color:var(--rail-mark)}
.nav-toggle{display:none;color:#fff;background:transparent;border-color:#ffffff40}
.nav-toggle:hover{border-color:var(--rail-mark)}
.rail-note{margin:auto 0 0;font-size:11px;line-height:1.6;color:#9fb8b3;padding:10px;border-top:1px solid #ffffff22;overflow-wrap:anywhere}
h1{font-size:24px;line-height:1.2;margin:0;letter-spacing:-.01em}h2{font-size:15px;margin:0}
.muted{color:var(--muted)}.small{font-size:12px}
main{padding:20px clamp(16px,3vw,44px) 64px;width:100%;max-width:1320px;min-width:0}
main:focus,#saved-request-title:focus,#setup-heading:focus{outline:none}
body.logs-open{overflow:hidden}
.strip{display:flex;flex-wrap:wrap;gap:8px 16px;justify-content:space-between;align-items:center;font-size:12px;color:var(--muted);margin-bottom:14px}
.page-head{display:flex;flex-wrap:wrap;gap:12px;justify-content:space-between;align-items:flex-end;margin-bottom:16px}
.pill-mode{display:inline-flex;align-items:center;gap:8px;padding:2px 10px;border-radius:999px;border:1px solid var(--line);font-size:12px;color:var(--muted);margin-right:10px;background:var(--panel)}
.dot{width:8px;height:8px;border-radius:50%;background:var(--muted);display:inline-block}
.dot.live{background:var(--live);animation:blink 1.4s ease-in-out infinite}
@keyframes blink{50%{opacity:.3}}
@keyframes rise{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
.enter>*{animation:rise .4s cubic-bezier(.16,1,.3,1) both}
.enter>*:nth-child(2){animation-delay:.04s}.enter>*:nth-child(3){animation-delay:.08s}.enter>*:nth-child(4){animation-delay:.12s}
.overview{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(260px,1fr);align-items:start;gap:14px}
#settings-error{grid-column:1/-1}
#settings-error:not([hidden]),#request-settings-error:not([hidden]){color:var(--warn);background:var(--warn-bg);border-radius:6px;padding:8px 12px;margin:0}
#request-warning:not([hidden]){color:var(--warn);background:var(--warn-bg);border-radius:6px;padding:8px 12px;margin:0 0 14px}
body.request-page #request-warning:not([hidden]){position:sticky;top:0;z-index:6;max-height:min(30vh,12rem);overflow-y:auto}
.overview-stack,.overview-side{display:grid;gap:14px;min-width:0}
.overview section{margin:0}
.overview h3{font-size:14px;margin:0;overflow-wrap:anywhere}
.side-note{margin:0;padding:0 2px}
#profiles{display:grid}
.quota-row{display:grid;grid-template-columns:minmax(min(14ch,100%),1fr) minmax(0,auto);align-items:center;gap:4px 12px;padding:10px 0}
.quota-row+.quota-row{border-top:1px solid var(--line)}
.quota-row:first-child{padding-top:2px}
.quota-row h3{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.quota-row .quota-detail{grid-column:1/-1;display:flex;flex-wrap:wrap;gap:4px 10px;align-items:center}
.quota-meter{display:flex;flex-wrap:wrap;align-items:center;justify-content:flex-end;gap:4px 8px;justify-self:end;text-align:right;min-width:0}
.segs{display:inline-flex;gap:3px;vertical-align:middle}.segs i{width:14px;height:8px;border-radius:2px;border:1px solid var(--muted)}
.segs i.on{background:var(--accent);border-color:var(--accent)}.segs.full i.on{background:var(--warn);border-color:var(--warn)}
.quota-meter .bar{width:96px;margin:0}
.quota-text.full{color:var(--warn);font-weight:600}
.quota-repos summary{cursor:pointer;color:var(--muted);font-size:12px}
.overview-list{list-style:none;margin:0;padding:0}
.overview-list>li{padding:10px 0}
.overview-list>li+li{border-top:1px solid var(--line)}
.overview-list>li:last-child{padding-bottom:0}
.overview-list>li:first-child{padding-top:2px}
.overview-row,.row-actions,.attempt-statuses{display:flex;align-items:center;flex-wrap:wrap;gap:6px 10px}
.overview-row{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:6px 12px}
.overview-row>div{min-width:0}
.overview-list .wrap,.attempt-statuses{overflow-wrap:anywhere}
.overview-list .truncate,.overview-list .request-link.truncate{display:block;max-width:100%;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.overview-list .request-id{font-family:var(--mono);font-size:12px;color:var(--muted)}
.overview-list .empty-row{color:var(--muted);padding:18px 0 8px;text-align:center}
.request-link{font:inherit;font-weight:600;text-align:left;text-decoration:underline;text-underline-offset:.18em;color:var(--accent);background:none;
  border:0;padding:2px 0;max-width:100%;overflow-wrap:anywhere;min-height:0;cursor:pointer}
.request-link:hover{color:var(--ink)}
#setup-panel,#group-panel,#group-form,#groups>details,.attempt-row{scroll-margin-top:80px}
#action-msg:not(:empty),#live-status:not(:empty){margin-top:8px}
#group-status:not(:empty){margin-top:8px;overflow-wrap:anywhere}
#groups [role="status"]:empty{margin:0}
.card,.panel{background:var(--panel);border:1px solid var(--line);border-radius:8px}
section{margin-top:14px}
.section-head{display:flex;justify-content:space-between;align-items:baseline;gap:8px;margin-bottom:10px}
.card{padding:14px 16px}.card-head{display:flex;justify-content:space-between;gap:8px;align-items:baseline}
.bar{height:8px;background:var(--track);border-radius:999px;overflow:hidden;margin:10px 0 6px;position:relative}
.bar-fill{height:100%;background:var(--accent);border-radius:999px;transition:width .6s ease}
.bar-fill.full{background:var(--warn)}
ul.repos{margin:6px 0 0;padding-left:18px;color:var(--muted);font-size:12px;word-break:break-all}
.elapsed{font-variant-numeric:tabular-nums;color:var(--ink);font-family:var(--mono);font-size:12px}
.panel{padding:14px 16px}
.toolbar{display:flex;flex-wrap:wrap;gap:10px;align-items:center;justify-content:space-between;margin-bottom:12px}
.filters{display:flex;flex-wrap:wrap;gap:8px}
.start-fields{display:grid;grid-template-columns:minmax(260px,2fr) minmax(180px,1fr) auto auto;gap:8px;margin-top:10px}
.start-fields>*{min-width:0}
#group-form{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:16px;margin:12px 0 20px}
#group-form h3{margin:0 0 12px;font-size:15px}
.request-fields{display:grid;grid-template-columns:minmax(0,2fr) minmax(0,1fr);gap:12px}
.request-field{display:grid;gap:4px;font-weight:600}
.request-field input{font-weight:400;background:var(--panel)}
.request-options{display:flex;flex-wrap:wrap;gap:6px 18px;margin:10px 0 16px}
.request-options label,.request-wait{display:flex;align-items:center;gap:6px}
.request-options input,.request-wait input,.reviewer-choice input{margin:0;accent-color:var(--accent)}
.request-options label:has(input:disabled){color:var(--muted)}
.request-reviewers{border:0;padding:0;margin:0;min-width:0}
.request-reviewers legend{padding:0;font-weight:650;margin-bottom:6px}
.reviewer-options{background:var(--panel);border:1px solid var(--line);border-radius:6px;overflow:hidden}
.reviewer-provider{margin:0;padding:7px 12px;color:var(--muted);font-size:12px;font-weight:650;background:var(--bg)}
.reviewer-provider:not(:first-child){border-top:1px solid var(--line)}
.reviewer-choice{display:grid;grid-template-columns:auto minmax(0,1fr) auto;align-items:center;gap:2px 10px;
  padding:9px 12px;border-top:1px solid var(--line);cursor:pointer}
.reviewer-choice:hover,.reviewer-choice:has(input:checked){background:var(--accent-soft)}
.reviewer-choice:focus-within{outline:2px solid var(--accent);outline-offset:-2px}
.reviewer-name{font-weight:600;overflow-wrap:anywhere}
.reviewer-availability{font-size:12px;color:var(--muted);font-variant-numeric:tabular-nums}
.reviewer-availability.full{color:var(--warn)}
.reviewer-next{grid-column:2/-1;color:var(--muted);font-size:12px;overflow-wrap:anywhere}
.reviewer-empty{margin:0;padding:10px 12px;overflow-wrap:anywhere}
.request-wait{margin-top:12px}
.request-footer{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px 16px;
  border-top:1px solid var(--line);margin-top:14px;padding-top:12px}
.request-footer p{margin:0}
#group-submit,.btn.primary{background:var(--accent);color:var(--on-accent);border-color:var(--accent);font-weight:650}
#group-submit:hover:not(:disabled),.btn.primary:hover{filter:brightness(1.12)}
#group-submit:disabled{opacity:.55;cursor:default}
.setup-layout{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:18px}
.setup-layout p{margin:6px 0 10px}
.setup-layout h3{margin:0;font-size:14px}
.setup-layout code{overflow-wrap:anywhere}
[hidden]{display:none!important}
.setup-column{min-width:0;overflow-wrap:anywhere}
.setup-column>h3{padding-bottom:8px;border-bottom:1px solid var(--line)}
.setup-form{display:grid;gap:10px;margin-top:12px;justify-items:start}
.setup-form .request-field{width:100%}
.setup-form p{margin:0}
.setup-command{display:block;padding:8px 10px;background:var(--bg);border:1px solid var(--line);border-radius:6px}
#setup-root-form .row-actions{margin-top:6px}
#setup-root{flex:1 1 250px;min-width:0}
#setup-repo-form,#setup-map-form{position:relative}
#setup-map-form{border-top:1px solid var(--line);padding-top:12px}
#setup-panel:has(+#overview){margin-top:0;margin-bottom:14px}
body.request-page :is(#overview,#setup-panel,#start-panel,#standalone-panel,#request-list-heading,#group-search,#group-form,.page-head){display:none}
body.request-page #group-panel{margin-top:0;border:none;box-shadow:none;background:none;padding:0}
.request-header{min-width:0;scroll-margin-top:80px}
html:has(body.request-page #request-warning:not([hidden])){scroll-padding-top:calc(min(30vh,12rem) + 16px)}
.request-header h2{overflow-wrap:anywhere;margin-top:10px;font-size:22px;letter-spacing:-.01em}
.request-input{color:var(--muted);overflow-wrap:anywhere;font-family:var(--mono)}
.report-reader{margin-top:10px;min-width:0}
.report-reader summary{font-weight:600}
.report-reader pre{max-height:55vh;overflow:auto;border:1px solid var(--line);border-radius:6px;padding:12px;margin:6px 0 0;
  background:var(--bg);white-space:pre-wrap;overflow-wrap:anywhere;font-size:12.5px}
#groups .request-history-row{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}
.saved-actions{border-top:1px solid var(--line);padding-top:12px;margin-top:12px}
.saved-actions h3{margin:0 0 6px}
#groups .request-history-row .request-link{margin:0}
.attempt-list{list-style:none;margin:14px 0;padding:0;border-top:1px solid var(--line)}
.attempt-row{padding:10px 0;border-bottom:1px solid var(--line);overflow-wrap:anywhere}
.attempt-row:focus{outline:2px solid var(--accent);outline-offset:3px}
.attempt-heading{display:flex;align-items:baseline;flex-wrap:wrap;gap:4px 12px}
.attempt-heading strong{min-width:0}
.attempt-row .row-actions details{flex-basis:100%;min-width:0}
.attempt-row .row-actions details:not([open]){flex-basis:auto}
.attempt-note{margin:4px 0}
#groups{display:grid;grid-template-columns:minmax(0,1fr);gap:8px;margin-top:10px}
#groups summary{overflow-wrap:anywhere;cursor:pointer}
#groups :is(button,select){max-width:100%;margin:4px 6px 0 0}
#groups button:disabled{color:var(--muted);cursor:default;border-color:var(--line)}
#groups :is(p,pre){overflow-wrap:anywhere}
#groups pre,.table-wrap pre{white-space:pre-wrap;overflow-wrap:anywhere}
@media (max-width:640px){td.nowrap{white-space:normal}}
@media (max-width:540px){.request-fields,.setup-layout{grid-template-columns:minmax(0,1fr)}}
select,input{font:inherit;color:var(--ink);background:var(--panel);border:1px solid var(--muted);border-radius:6px;padding:6px 8px;min-width:0;min-height:34px}
input::placeholder{color:var(--muted)}
input[type=search]{width:min(280px,100%)}
.table-wrap{overflow-x:auto;border-top:1px solid var(--line)}
table{width:100%;min-width:860px;border-collapse:collapse}
th,td{text-align:left;padding:9px 10px;border-bottom:1px solid var(--line);vertical-align:top;font-size:13px}
th{color:var(--muted);font-weight:600;font-size:12px;white-space:nowrap}
tbody tr:hover{background:var(--accent-soft)}
td.wrap{word-break:break-all;min-width:160px}td.nowrap{white-space:nowrap}
.pill{display:inline-flex;align-items:center;gap:5px;padding:1px 8px;border-radius:999px;font-size:12px;font-weight:650;white-space:nowrap;
  border:1px solid var(--line);background:var(--bg);color:var(--muted)}
.pill::before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor;flex:none}
.pill.ok{color:var(--ok);background:var(--ok-bg);border-color:transparent}
.pill.bad{color:var(--bad);background:var(--bad-bg);border-color:transparent}
.pill.warn{color:var(--warn);background:var(--warn-bg);border-color:transparent}
.pill.live{color:var(--accent);background:var(--accent-soft);border-color:transparent}
.pill.live::before{animation:blink 1.4s ease-in-out infinite}
.pill.queued{color:var(--warn);background:var(--warn-bg);border:1px dashed var(--warn)}
.pill.queued::before{background:transparent;border:1px solid currentColor}
.pill.muted{color:var(--muted)}
button,a.btn{font:inherit;font-size:13px;color:var(--ink);background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:5px 12px;
  cursor:pointer;text-decoration:none;display:inline-flex;align-items:center;justify-content:center;min-height:34px}
button:hover,a.btn:hover{border-color:var(--accent)}
button:disabled{opacity:.55;cursor:not-allowed}
button:disabled:hover{border-color:var(--line)}
button[data-stop],button[data-action="stop"]{color:var(--bad);border-color:var(--bad)}
button[data-stop]:hover,button[data-action="stop"]:hover{background:var(--bad-bg)}
summary{cursor:pointer}
dialog:not([open]){display:none}
dialog{width:min(1100px,96vw);height:min(86vh,900px);border:1px solid var(--line);border-radius:8px;background:var(--panel);color:var(--ink);padding:0;flex-direction:column;box-shadow:0 20px 60px rgba(0,0,0,.35)}
dialog[open]{display:flex;flex-direction:column;animation:rise .25s ease both}
dialog::backdrop{background:rgba(5,8,14,.55)}
dialog .dlg-head{display:flex;justify-content:space-between;align-items:center;gap:8px;padding:12px 16px;border-bottom:1px solid var(--line)}
dialog pre{margin:0;padding:16px;overflow:auto;flex:1;white-space:pre-wrap;word-break:break-word;font:12.5px/1.55 var(--mono)}
.empty{color:var(--muted);text-align:center;padding:28px 0}
.logs-head .actions{display:flex;gap:8px;flex-shrink:0}
th[data-sort]{cursor:pointer;user-select:none}
th[data-sort]:hover{color:var(--ink)}
th[data-dir="1"]::after{content:" \\25B2"}
th[data-dir="-1"]::after{content:" \\25BC"}
.logs-aside{position:fixed;inset:0;width:100vw;height:100vh;display:none;flex-direction:column;background:var(--panel);z-index:8}
.logs-aside.open{display:flex;animation:rise .25s ease both}
.logs-head{display:flex;justify-content:space-between;align-items:center;gap:8px;padding:12px 16px;border-bottom:1px solid var(--line);overflow-wrap:anywhere}
.logs-body{margin:0;padding:14px 16px;overflow:auto;flex:1;white-space:pre-wrap;word-break:break-word;font:12px/1.55 var(--mono);color:var(--ink)}
@media (max-width:1080px){.overview{grid-template-columns:minmax(0,1fr)}}
@media (max-width:860px){
  .shell{grid-template-columns:minmax(0,1fr)}
  .rail{height:auto;padding:6px 12px;flex-direction:column;gap:0}
  .brand{padding:0 4px}
  .nav-toggle{display:inline-flex}
  .nav-links,.rail-note{display:none}
  .rail.open .nav-links{display:flex;padding:6px 0 10px}
  .rail.open .rail-note{display:block;margin-top:4px}
  .nav-links a{min-height:44px}
  #setup-panel,#group-panel,#group-form,#groups>details,.attempt-row,.request-header{scroll-margin-top:72px}
  html:has(body.request-page #request-warning:not([hidden])){scroll-padding-top:calc(min(30vh,12rem) + 72px)}
  body.request-page #request-warning:not([hidden]){top:56px}
  body.request-page:has(.rail.open) #request-warning:not([hidden]){position:static}
}
@media (max-width:760px){
  .start-fields{grid-template-columns:minmax(0,1fr) minmax(0,1fr)}.start-fields #start-repo{grid-column:1/-1;width:100%}.start-fields #start-btn,.start-fields #start-check{grid-column:1/-1;justify-self:start}
  button,a.btn,select,input:not([type=checkbox]),summary{min-height:44px}
  .request-link{min-height:44px;padding:10px 0}
  .overview-row{grid-template-columns:minmax(0,1fr)}
  .page-head .btn{flex:1 1 auto}
}
@media (max-width:640px){.toolbar{align-items:stretch;flex-direction:column}.filters>*{flex:1 1 140px}.filters input[type=search]{width:auto}.table-wrap{margin-inline:-16px;padding-inline:16px}table{min-width:0}thead{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}tbody tr{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);border-bottom:1px solid var(--line);padding:8px 0}td{display:flex;flex-direction:column;gap:2px;border:0;padding:6px 8px;min-width:0;overflow-wrap:anywhere}td::before{content:attr(data-label);color:var(--muted);font-size:10px;font-weight:600;text-transform:uppercase;letter-spacing:.04em}td:nth-child(3),td:nth-child(4){grid-column:1/-1}dialog{width:100vw;height:100vh;max-height:100vh;border-radius:0}.logs-aside{width:100vw}}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}}
__PCT_CSS__
</style>
</head>
<body>
<a class="skip-link" id="skip-link" href="#main">Skip to content</a>
<div class="shell">
<nav class="rail" id="rail" aria-label="Main">
  <div class="rail-top">
    <span class="brand">fluffle<i>.</i></span>
    <button type="button" class="nav-toggle" id="nav-toggle" aria-expanded="false" aria-controls="nav-links">Menu</button>
  </div>
  <div class="nav-links" id="nav-links">
    <a href="#overview" id="nav-overview">Overview</a>
    <a href="#group-form" id="nav-new" hidden>New request</a>
    <a href="#group-panel" id="nav-history">History</a>
    <a href="#setup-panel" id="setup-link" hidden>Profiles</a>
  </div>
  <p class="rail-note" id="rail-note"></p>
</nav>
<main class="enter" id="main" tabindex="-1">
  <div class="strip">
    <div><span class="pill-mode" id="mode" role="status"><span class="dot" id="mode-dot"></span><span id="mode-text"></span></span><span class="muted small" id="generated"></span></div>
    <div id="notify-controls" hidden>
      <button type="button" id="notify" aria-pressed="false">Notify when reviews finish</button>
      <span id="notify-status" role="status"></span>
    </div>
  </div>
  <div class="page-head">
    <h1>Reviews</h1>
    <a href="#group-form" class="btn primary" id="new-request" hidden>New review request</a>
  </div>
  <p class="small" id="request-warning" role="status" tabindex="0" hidden></p>
  <div class="overview" id="overview">
    <p class="small" id="settings-error" role="status" hidden></p>
    <div class="overview-stack">
      <section class="panel" aria-labelledby="active-heading">
        <div class="section-head"><h2 id="active-heading">Active now</h2><span class="muted small" id="live-count" role="status"></span></div>
        <ul class="overview-list" id="live"></ul>
        <div class="muted small" id="live-status" role="status"></div>
      </section>
      <section class="panel" id="attention-panel" aria-labelledby="attention-heading">
        <div class="section-head"><h2 id="attention-heading">Needs attention</h2></div>
        <ul class="overview-list" id="attention"></ul>
      </section>
      <section class="panel" id="recent-panel" aria-labelledby="recent-heading">
        <div class="section-head"><h2 id="recent-heading">Recent requests</h2><a href="#group-panel" class="small">All requests</a></div>
        <ul class="overview-list" id="recent"></ul>
      </section>
    </div>
    <aside class="overview-side" aria-label="Profiles">
      <section class="panel" aria-labelledby="quota-heading">
        <div class="section-head"><h2 id="quota-heading">Quota this hour</h2><span class="muted small">Local target, rolling hour</span></div>
        <div id="profiles"></div>
      </section>
      <p class="muted small side-note">At its hourly target a profile still submits reviews unless you turn on waiting,
        and CodeRabbit may refuse them. Fluffle never switches a review to another profile.</p>
    </aside>
  </div>

  <section class="panel" id="setup-panel" aria-labelledby="setup-heading" hidden>
    <p class="muted small" id="review-policy"></p>
    <div class="section-head"><h2 id="setup-heading" tabindex="-1">Provider and repository setup</h2></div>
    <p class="muted small" id="setup-first-run" hidden>New to Fluffle? In a terminal, run
      <code>__SETUP_COMMAND__</code>, then <code>__NEXT_STEP__</code> to map a repository and sign in.
      The forms below do the <code>__NEXT_STEP__</code> part; <code>__SETUP_COMMAND__</code> still
      prepares Docker and the runner image.</p>
    <form id="setup-root-form" hidden>
      <label class="request-field" for="setup-root">Folder that contains your repositories</label>
      <div class="row-actions">
        <input id="setup-root" placeholder="Absolute folder path" autocomplete="off" spellcheck="false" required>
        <button type="submit">Save repository root</button>
      </div>
      <p class="muted small" id="setup-root-status" role="status"></p>
    </form>
    <div class="setup-layout" id="setup-configured" hidden>
      <div class="setup-column">
        <h3>CodeRabbit accounts</h3>
        <form id="setup-profile-form" class="setup-form">
          <label class="request-field">Profile name
            <input id="setup-profile-name" placeholder="e.g. team-a" autocomplete="off" spellcheck="false" maxlength="64"
                   pattern="[A-Za-z0-9_][A-Za-z0-9_\\-]*" required>
          </label>
          <label class="request-field">Local hourly target
            <input id="setup-profile-limit" type="number" min="1" step="1" value="3" required>
          </label>
          <button type="submit">Add CodeRabbit profile</button>
          <p class="muted small" id="setup-profile-status" role="status"></p>
        </form>
        <div id="setup-sign-in" class="setup-form" hidden>
          <label class="request-field">Profile to sign in or check
            <select id="setup-auth-profile"></select>
          </label>
          <p class="muted small">Run this command in a terminal and choose the intended CodeRabbit account.</p>
          <code id="setup-login-command" class="setup-command"></code>
          <div class="row-actions">
            <button type="button" id="setup-login-copy">Copy login command</button>
            <button type="button" id="setup-auth-check">Check CodeRabbit sign-in</button>
          </div>
          <p class="muted small" id="setup-auth-status" role="status"></p>
        </div>
      </div>
      <div class="setup-column">
        <h3>Git repository mapping</h3>
        <p class="muted small wrap" id="setup-root-display"></p>
        <form id="setup-repo-form" class="setup-form">
          <label class="request-field">Local Git checkout
            <input id="setup-repo" list="repo-options" placeholder="e.g. projects/app" autocomplete="off" spellcheck="false" required>
          </label>
          <div class="row-actions"><button type="submit" id="setup-check">Check repository</button></div>
          <p class="muted small" id="setup-status" role="status"></p>
        </form>
        <form id="setup-map-form" class="setup-form" hidden>
          <label class="request-field">Default reviewer
            <select id="setup-map-profile" required></select>
          </label>
          <div class="row-actions">
            <button type="submit" id="setup-map">Save repository mapping</button>
            <button type="button" id="setup-use" hidden>Use checkout in new request</button>
          </div>
          <p class="muted small" id="setup-map-status" role="status"></p>
        </form>
      </div>
    </div>
  </section>

  <section class="panel" id="start-panel">
    <div class="section-head flush"><h2>Start a review</h2><span class="muted small">Starts without waiting for the hourly target</span></div>
    <div class="start-fields">
      <input id="start-repo" type="text" list="repo-options" autocomplete="off" spellcheck="false"
             placeholder="Repo path, e.g. projects/app or /full/path/to/repo"
             aria-label="Repository path to review">
      <datalist id="repo-options"></datalist>
      <select id="start-profile" aria-label="Profile to use (needed only for a repo not yet mapped)"></select>
      <button type="button" id="start-btn">Start review</button>
      <button type="button" id="start-check" hidden>Check checkout again</button>
    </div>
  <div class="muted small" id="checkout-msg" role="status" aria-live="polite"></div>
  <div class="muted small" id="action-msg" role="status" aria-live="polite"></div>
  </section>

  <section class="panel" id="group-panel">
    <div class="section-head" id="request-list-heading"><h2>Review requests</h2></div>
    <a href="#group-panel" id="back-to-requests" hidden>Back to review requests</a>
    <p class="muted small" id="request-settings-error" role="status" hidden></p>
    <p id="request-progress" class="small muted" role="status" hidden></p>
    <form id="group-form" aria-labelledby="group-form-heading" hidden>
      <h3 id="group-form-heading">New review request</h3>
      <div class="request-fields">
        <label class="request-field">Repository
          <input id="group-repo" list="repo-options" placeholder="e.g. projects/app" autocomplete="off" spellcheck="false" required>
        </label>
        <label class="request-field">Base revision
          <input id="group-base" placeholder="e.g. main" spellcheck="false" required>
        </label>
      </div>
      <div class="request-options">
        <label><input type="checkbox" id="group-local"> Review local edits against saved HEAD</label>
        <label><input type="checkbox" id="group-untracked" disabled> Include untracked files</label>
      </div>
      <fieldset class="request-reviewers" aria-describedby="group-selection">
        <legend>Reviewers</legend>
        <div class="reviewer-options" id="group-profiles"></div>
      </fieldset>
      <label class="request-wait"><input type="checkbox" id="group-wait"> Wait when a profile reaches its hourly target</label>
      <div class="request-footer">
        <p class="muted small" id="group-selection" role="status"></p>
        <button id="group-submit" type="submit">Start request</button>
      </div>
      <div id="group-status" class="muted small" role="status"></div>
    </form>
    <input id="group-search" type="search" aria-label="Find review requests" placeholder="Search requests and runs">
    <div id="groups"></div>
  </section>

  <section class="panel" id="standalone-panel">
    <div class="toolbar">
      <div><h2>Finished standalone runs</h2><div class="muted small" id="count" role="status" tabindex="-1"></div></div>
      <div class="filters">
        <select id="f-profile" aria-label="Filter by profile"><option value="">All profiles</option></select>
        <select id="f-result" aria-label="Filter by result">
          <option value="">Any result</option>
          <option value="success">success</option>
          <option value="failure">failure</option>
          <option value="interrupted">interrupted</option>
          <option value="rate_limited">provider limit</option>
          <option value="incomplete">incomplete</option>
          <option value="blocked">blocked</option>
          <option value="skipped">skipped</option>
          <option value="reused">reused</option>
        </select>
        <input id="f-q" type="search" placeholder="Search repo, branch, id" aria-label="Search runs">
      </div>
    </div>
    <nav id="run-pages" class="toolbar" aria-label="Finished standalone runs" hidden>
      <button type="button" id="runs-prev" aria-controls="runs">Previous</button>
      <span class="small" id="run-page"></span>
      <button type="button" id="runs-next" aria-controls="runs">Next</button>
    </nav>
    <div class="table-wrap">
      <table>
        <thead><tr><th data-sort="started" tabindex="0">Started</th><th data-sort="profile" tabindex="0">Profile</th><th data-sort="repository" tabindex="0">Repository</th><th data-sort="branch" tabindex="0">Branch</th><th data-sort="result" tabindex="0">Result</th><th data-sort="exit" tabindex="0">Exit</th><th>Report</th><th>Action</th></tr></thead>
        <tbody id="runs"></tbody>
      </table>
    </div>
  </section>
</main>
</div>
<aside class="logs-aside" id="logs" role="dialog" aria-modal="true" aria-label="Log or report">
  <div class="logs-head">
    <div><strong id="logs-title"></strong><div class="muted small" id="logs-status"></div></div>
    <div class="actions">
      <button type="button" id="logs-copy">Copy</button>
      <button type="button" id="logs-close">Close</button>
    </div>
  </div>
  <pre class="logs-body" id="logs-body"></pre>
</aside>
<script nonce="__NONCE__">
"use strict";
const SERVED = __SERVED__;
const GROUPED_ACTIONS = __GROUPED_ACTIONS__;
let DATA = __DATA__;
const $ = (id) => document.getElementById(id);
const filters = { profile: "", result: "", q: "" };


function node(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined && text !== null) n.textContent = String(text);
  return n;
}
function pill(result) {
  const cls = { success: "ok", failure: "bad", blocked: "bad", incomplete: "warn", interrupted: "warn" }[result] || "muted";
  return node("span", "pill " + cls, result === "rate_limited" ? "Provider limit" : result || "unknown");
}
function fmtElapsed(seconds) {
  seconds = Math.max(0, Math.floor(seconds));
  const h = Math.floor(seconds / 3600), m = Math.floor((seconds % 3600) / 60), s = seconds % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return h ? h + ":" + pad(m) + ":" + pad(s) : pad(m) + ":" + pad(s);
}
function clientNow() { return Date.now() / 1000 + (DATA.clock_skew || 0); }

function requestLink(label, source, requestId, runId = "") {
  const link = node("button", "request-link", label);
  link.type = "button";
  link.title = label;
  link.id = [source, requestId, runId].filter(Boolean).join("-");
  link.dataset.openRequest = requestId;
  if (runId) link.dataset.openRun = runId;
  return link;
}
function renderLive(attempts) {
  const wrap = $("live");
  wrap.replaceChildren();
  const queued = DATA.live.filter((run) => run.status === "waiting").length;
  const count = DATA.live.length ? (DATA.live.length - queued) + " running · " + queued + " queued" : "No running or queued reviews";
  if ($("live-count").textContent !== count) $("live-count").textContent = count;
  for (const run of DATA.live) {
    const row = node("li", "overview-row");
    const title = node("div");
    const actions = node("div", "row-actions");
    const grouped = attempts.get(run.request_id);
    const status = node("div", "attempt-statuses");
    status.append(attemptPill(run.status), node("span", "small", grouped ? reviewerLabel(grouped) : run.profile));
    const repository = run.grouped_request_id
      ? requestLink(run.repository, "live-request", run.grouped_request_id, run.request_id)
      : node("div", "", run.repository);
    repository.className = (repository.className + " truncate").trim();
    repository.title = run.repository;
    title.append(status, repository);
    const context = [run.branch && "Branch " + run.branch, run.started && "Started " + run.started].filter(Boolean);
    if (context.length) title.append(node("div", "muted small wrap", context.join(" · ")));
    if (run.status === "waiting") {
      title.append(node("div", "muted small", queueLabel(run)));
    } else {
      const elapsed = node("span", "elapsed", fmtElapsed(clientNow() - run.started_epoch));
      elapsed.dataset.started = String(run.started_epoch);
      const timing = node("div", "muted small", "Elapsed ");
      timing.append(elapsed);
      title.append(timing);
    }
    if (SERVED) {
      const log = node("button", "", "Log");
      log.type = "button";
      log.id = "live-log-" + run.request_id;
      log.dataset.log = run.request_id;
      if (run.grouped_request_id) log.dataset.grouped = "true";
      log.dataset.title = run.profile + " / " + run.repository;
      const stop = node("button", "", "Stop");
      stop.type = "button";
      stop.id = "live-stop-" + run.request_id;
      stop.dataset.stop = run.request_id;
      stop.dataset.groupedRequest = run.grouped_request_id || "";
      actions.append(log, stop);
    }
    row.append(title, actions);
    wrap.append(row);
  }
  if (!DATA.live.length) wrap.append(node("li", "empty-row", "Nothing is running or queued."));
}
function renderOverview(requests) {
  const attempts = new Map(requests.flatMap((request) => request.runs.map((run) => [run.id, run])));
  renderLive(attempts);
  const attention = requests.map((request) => ({
    ...request, runs: attentionRuns(request.runs),
  })).filter((request) => request.runs.length);
  renderRequestList("attention", attention, "No requests need attention.");
  renderRequestList("recent", requests.slice(0, 5), "No saved requests yet.");
  $("attention-panel").hidden = $("recent-panel").hidden = !GROUPED_ACTIONS && !requests.length;
}
function renderRequestList(id, requests, empty) {
  const list = $(id);
  list.replaceChildren();
  if (!requests.length) list.append(node("li", "empty-row", empty));
  for (const request of requests) {
    const row = node("li", "overview-row");
    const identity = node("div");
    const outcomes = node("div", "attempt-statuses");
    if (id === "attention") {
      for (const run of request.runs) {
        const link = requestLink(reviewerLabel(run), id, request.id, run.id);
        link.setAttribute("aria-label", reviewerLabel(run) + " · " + attemptLabel(run.status) + " · " + request.repository);
        const outcome = node("div", "attempt-statuses");
        outcome.append(attemptPill(run.status), link);
        outcomes.append(outcome);
      }
      const repository = node("strong", "truncate", request.repository);
      repository.title = request.repository;
      identity.append(repository, outcomes);
      const options = requestLink("Review options", "attention-options", request.id);
      options.className = "btn";
      options.setAttribute("aria-label", "Review options for " + request.repository);
      row.append(identity, options);
    } else {
      const counts = new Map();
      for (const run of request.runs) counts.set(run.status, (counts.get(run.status) || 0) + 1);
      for (const [status, count] of counts) outcomes.append(attemptPill(status, count));
      const link = requestLink(request.repository, id, request.id);
      link.className += " truncate";
      identity.append(link, node("div", "request-id truncate", request.id));
      row.append(identity, outcomes);
    }
    list.append(row);
  }
}
function tickElapsed() {
  for (const el of document.querySelectorAll(".elapsed[data-started]")) {
    el.textContent = fmtElapsed(clientNow() - Number(el.dataset.started));
  }
}
function quotaMeter(p) {
  const full = p.used >= p.limit;
  const label = p.used + " of " + p.limit + " used this hour";
  let meter;
  if (p.limit > 0 && p.limit <= 10) {
    meter = node("span", "segs" + (full ? " full" : ""));
    for (let slot = 0; slot < p.limit; slot++) meter.append(node("i", slot < p.used ? "on" : ""));
  } else {
    meter = node("div", "bar");
    const pct = p.limit ? Math.min(100, (p.used / p.limit) * 100) : 0;
    const fill = node("div", "bar-fill" + (full ? " full" : ""));
    fill.classList.add("p" + Math.round(pct / 5) * 5);
    meter.append(fill);
  }
  meter.setAttribute("role", "img");
  meter.setAttribute("aria-label", label);
  return meter;
}
function quotaText(p) {
  if (p.used < p.limit) return (p.limit - p.used) + " of " + p.limit + " free";
  return "At hourly target" + (p.used > p.limit ? " (" + p.used + " of " + p.limit + " used)" : "")
    + (p.next_slot ? " · next slot " + p.next_slot : "");
}
const signInState = new Map();
// Repository lists the person expanded, by profile name. Rows are rebuilt on every refresh.
const openProfileRepos = new Set();
function renderProfiles() {
  const wrap = $("profiles");
  wrap.replaceChildren();
  const names = new Set(DATA.profiles.map((p) => p.name));
  for (const name of openProfileRepos) if (!names.has(name)) openProfileRepos.delete(name);
  if (!DATA.profiles.length) wrap.append(node("p", "muted small", "No profiles configured."));
  for (const p of DATA.profiles) {
    const row = node("article", "quota-row");
    const name = node("h3", "", p.name);
    name.title = providerName(p) + " · " + p.name;
    const meter = node("div", "quota-meter");
    meter.append(quotaMeter(p), node("span", "small quota-text" + (p.used >= p.limit ? " full" : ""), quotaText(p)));
    const detail = node("div", "quota-detail");
    detail.append(node("span", "muted small", providerName(p)));
    if (p.running) detail.append(attemptPill("running", p.running));
    if (signInState.get(p.name) === false) detail.append(node("span", "pill warn", "Sign-in not confirmed"));
    else if (signInState.get(p.name) === true) detail.append(node("span", "pill ok", "Signed in"));
    const repos = node("details", "quota-repos");
    repos.open = openProfileRepos.has(p.name);
    repos.addEventListener("toggle", () => {
      if (repos.open) openProfileRepos.add(p.name);
      else openProfileRepos.delete(p.name);
    });
    const summary = node("summary", "", p.repos.length === 1 ? "1 repository mapped" : p.repos.length + " repositories mapped");
    summary.dataset.profileRepos = p.name;
    repos.append(summary);
    const list = node("ul", "repos");
    for (const r of p.repos) list.append(node("li", "", r));
    repos.append(list);
    if (p.repos.length) detail.append(repos);
    else detail.append(node("span", "muted small", "No repositories mapped"));
    row.append(name, meter, detail);
    wrap.append(row);
  }
}
function filteredRuns(runs) {
  const q = filters.q.trim().toLowerCase();
  return runs.filter((r) =>
    (!filters.profile || r.profile === filters.profile) &&
    (!filters.result || r.result === filters.result) &&
    (!q || [r.repository, r.branch, r.request_id, r.profile].join(" ").toLowerCase().includes(q)));
}
const RUN_PAGE_SIZE = 25;
let runPage = 0;
let runPageChosen = false; // a page the person asked for wins over the run that is kept in view
let runChoices = 0; // counts pages, filters and sorts the person asked for
// The server filters, sorts and pages the history. A snapshot holds all of it and has no server.
function historyPage(page = runPage) {
  if (DATA.history) return {...DATA.history, rows: DATA.runs};
  const rows = sortRows(filteredRuns(DATA.runs));
  const pages = Math.max(1, Math.ceil(rows.length / RUN_PAGE_SIZE));
  runPage = Math.max(0, Math.min(page, pages - 1));
  const start = runPage * RUN_PAGE_SIZE;
  return {rows: rows.slice(start, start + RUN_PAGE_SIZE), page: runPage, pages, start, matching: rows.length, total: DATA.runs.length};
}
function historyAnchor() {
  // The full-screen report hides the pager. Keep its opener on the rendered page for close.
  if (LOG && LOG.opener?.id === "report-legacy-" + LOG.id) return LOG.id;
  const active = document.activeElement;
  return ($("runs").contains(active) && active.closest("tr")?.dataset.run) || "";
}
function historyQuery() {
  const query = new URLSearchParams({page: runPage, sort: SORT.key, dir: SORT.dir === 1 ? "asc" : "desc", ...filters});
  if (!runPageChosen) query.set("anchor", historyAnchor());
  const saved = savedLocation();
  if (saved) query.set("request", saved[1] || "");
  return query.toString();
}
function showRuns(page) {
  if (!DATA.history) { renderRuns(page); return; }
  runPage = page;
  runPageChosen = true;
  runChoices++;
  void refresh({afterAction: true});
}
const expandedEvidence = new Set();
function reportCell(r, view = "legacy") {
  const cell = node("td", "nowrap");
  cell.dataset.label = "Report";
  if (r.evidence) {
    const details = node("details");
    details.dataset.evidenceRun = view + ":" + r.request_id;
    const summary = node("summary", "wrap", r.evidence.usage_summary || "Evidence");
    summary.dataset.evidenceRun = view + ":" + r.request_id;
    if (expandedEvidence.has(details.dataset.evidenceRun)) details.open = true;
    details.append(summary, node("pre", "wrap", JSON.stringify(r.evidence, null, 2)));
    cell.append(details);
  } else if (r.pruned?.includes("evidence")) {
    cell.append(node("span", "muted small", "Evidence pruned"), " ");
  }
  if (!r.has_report) {
    cell.append(node("span", "muted small", r.pruned?.includes("report") ? "Report pruned" : "none"));
    return cell;
  }
  if (SERVED && r.report_inline) {
    const b = node("button", "", "View");
    b.type = "button";
    b.dataset.id = r.request_id;
    b.id = "report-" + view + "-" + r.request_id;
    b.dataset.title = r.profile + " / " + r.repository;
    cell.append(b);
  } else if (!SERVED) {
    const a = node("a", "btn", "Open file");
    a.id = "report-" + view + "-" + r.request_id;
    a.href = r.report_path;
    cell.append(a);
  } else {
    cell.append(node("span", "muted small", "Too large to display here."));
  }
  return cell;
}
function actionCell(r) {
  const cell = node("td", "nowrap");
  cell.dataset.label = "Action";
  if (!SERVED) { cell.append(node("span", "muted small", "")); return cell; }
  const hasSavedScope = Array.isArray(r.evidence?.replay_args);
  const b = node("button", "", hasSavedScope ? "Run again with same scope" : "Run again with default scope");
  b.type = "button";
  b.id = "rerun-" + r.request_id;
  b.dataset.repo = r.repository.startsWith("~") ? "./" + r.repository : r.repository;
  // Keep the profile this review used, so a repository that is unmapped (or mapped elsewhere now)
  // reruns on the same profile the person reviewed with.
  b.dataset.profile = r.profile || "";
  b.dataset.scope = JSON.stringify(hasSavedScope ? r.evidence.replay_args : []);
  b.dataset.hasSavedScope = String(hasSavedScope);
  cell.append(b);
  return cell;
}
function renderRuns(page) {
  const body = $("runs");
  for (const details of body.querySelectorAll("details[data-evidence-run]")) {
    if (details.open) expandedEvidence.add(details.dataset.evidenceRun);
    else expandedEvidence.delete(details.dataset.evidenceRun);
  }
  const active = document.activeElement;
  const focusedRow = body.contains(active) && active.closest("tr");
  const {rows: visible, page: shown, pages, start, matching, total} = historyPage(page);
  const range = matching ? (start + 1) + "–" + (start + visible.length) + " of " : "";
  const count = range + matching + (matching === total ? " finished" : " matching · " + total + " finished");
  if ($("count").textContent !== count) $("count").textContent = count;
  const prev = $("runs-prev"), next = $("runs-next");
  $("run-page").textContent = "Page " + (shown + 1) + " of " + pages;
  $("run-pages").hidden = pages === 1;
  prev.disabled = shown === 0;
  next.disabled = shown === pages - 1;
  if ((active === prev || active === next) && active.disabled) {
    (pages === 1 ? $("count") : active === prev ? next : prev).focus({preventScroll: true});
  }
  body.replaceChildren();
  if (focusedRow && !visible.some((r) => r.request_id === focusedRow.dataset.run)) {
    $("count").focus({preventScroll: true});
  }
  if (!matching) {
    const tr = document.createElement("tr");
    const td = node("td", "empty", total ? "No runs match these filters." : "No finished reviews yet.");
    td.colSpan = 8;
    tr.append(td);
    body.append(tr);
    return;
  }
  for (const r of visible) {
    const tr = document.createElement("tr");
    tr.dataset.run = r.request_id;
    const resultCell = node("td", "nowrap");
    resultCell.dataset.label = "Result";
    resultCell.append(pill(r.result));
    const started = node("td", "nowrap", r.started); started.dataset.label = "Started";
    const profile = node("td", "nowrap", r.profile); profile.dataset.label = "Profile";
    const repository = node("td", "wrap", r.repository); repository.dataset.label = "Repository";
    const branch = node("td", "wrap", r.branch); branch.dataset.label = "Branch";
    const exit = node("td", "nowrap", r.exit_code); exit.dataset.label = "Exit";
    tr.append(started, profile, repository, branch, resultCell, exit, reportCell(r), actionCell(r));
    body.append(tr);
  }
}
function fillFilters() {
  const sel = $("f-profile"), current = sel.value;
  while (sel.options.length > 1) sel.remove(1);
  for (const p of DATA.profiles) sel.add(new Option(p.name, p.name));
  sel.value = current && DATA.profiles.some((profile) => profile.name === current) ? current : "";
  if (filters.profile !== sel.value) { // the filtered profile is gone
    filters.profile = sel.value;
    showRuns(0);
  }
}
function focusIdentity(target) {
  if (!target) return null;
  if (target.id) return '#' + CSS.escape(target.id);
  if (target.matches && target.matches('button[data-id]')) return 'button[data-id="' + CSS.escape(target.dataset.id) + '"]';
  if (target.matches && target.matches('button[data-repo]')) {
    return 'button[data-repo="' + CSS.escape(target.dataset.repo) + '"][data-profile="' + CSS.escape(target.dataset.profile || '') + '"]';
  }
  if (target.matches && target.matches('summary[data-evidence-run]')) {
    return 'summary[data-evidence-run="' + CSS.escape(target.dataset.evidenceRun) + '"]';
  }
  if (target.matches && target.matches('summary[data-profile-repos]')) {
    return 'summary[data-profile-repos="' + CSS.escape(target.dataset.profileRepos) + '"]';
  }
  return null;
}
function restoreRenderedFocus(identity) {
  if (!identity || $("logs").classList.contains("open")) return;
  const replacement = document.querySelector(identity);
  if (replacement && document.activeElement !== replacement) replacement.focus({ preventScroll: true });
}
function renderAll() {
  const focus = focusIdentity(document.activeElement);
  $("generated").textContent = "Updated " + DATA.generated;
  const requestWarnings = DATA.request_warnings || [];
  $("request-warning").textContent = requestWarnings.join(" ");
  $("request-warning").hidden = !requestWarnings.length;
  syncSettingsErrors();
  const requests = dashboardRequests(DATA);
  renderOverview(requests); renderProfiles(); fillFilters(); fillRepos(); renderRuns(); renderGroups(requests);
  if (SERVED) renderSetup();
  $("setup-link").hidden = !SERVED || Boolean(DATA.settings_error);
  $("new-request").hidden = !GROUPED_ACTIONS || Boolean(DATA.settings_error);
  $("nav-new").hidden = $("new-request").hidden;
  if (GROUPED_ACTIONS) renderReviewerPicker();
  // Re-rendering replaces live controls. Keep keyboard focus on its matching control.
  restoreRenderedFocus(focus);
}
function syncSettingsErrors(requestPage = Boolean(savedLocation())) {
  const message = DATA.settings_error || "";
  $("settings-error").textContent = message;
  $("request-settings-error").textContent = message;
  $("settings-error").hidden = !message || requestPage;
  $("request-settings-error").hidden = !message || !requestPage;
}
const groupProfileSelection = new Map();
const groupActionMessages = new Map();
const evidenceOpenSelection = new Set();
const pendingGroupActions = new Set();
const pendingLatestChecks = new Set();
function restoreLatestButtons(group) {
  for (const current of $("groups").querySelectorAll('button[data-action="latest"]')) {
    if (current.dataset.group === group) current.disabled = Boolean(DATA.settings_error);
  }
}
function groupButton(label, request, action, run = "") {
  const button = node("button", "", label);
  button.type = "button";
  button.id = [request, action, run].filter(Boolean).join("-");
  button.dataset.group = request;
  button.dataset.action = action;
  if (run) button.dataset.run = run;
  return button;
}
const PROVIDER_NAMES = new Map([["coderabbit", "CodeRabbit"], ["pr-agent", "PR-Agent"]]);
function providerName(item) {
  return PROVIDER_NAMES.get(item.provider) || item.provider || "Unknown provider";
}
function reviewerLabel(run) {
  return providerName(run) + " · " + run.profile;
}
const ATTENTION_STATUSES = new Set(["blocked", "failure", "incomplete", "refused", "stopped"]);
const OUTSTANDING_STATUSES = new Set(["pending", "running", "waiting"]);
const isOutstanding = (run) => OUTSTANDING_STATUSES.has(run.status);
const ATTEMPT_LABELS = new Map([
  ["pending", "Starting"], ["running", "Running"], ["waiting", "Queued"],
  ["complete", "Complete"], ["failure", "Failed"], ["incomplete", "Incomplete"],
  ["blocked", "Blocked"], ["refused", "Refused"], ["stopped", "Stopped"],
  ["skipped", "Skipped"], ["reused", "Reused"],
]);
function attemptLabel(status) {
  return ATTEMPT_LABELS.get(status) || "Unknown";
}
function attemptPill(status, count = 1) {
  const tone = {complete: "ok", failure: "bad", blocked: "bad", running: "live", waiting: "queued", incomplete: "warn", refused: "warn"};
  const label = (count > 1 ? count + " " : "") + attemptLabel(status);
  return node("span", "pill " + (Object.hasOwn(tone, status) ? tone[status] : "muted"), label);
}
function attentionRuns(runs) {
  const latestByReviewer = new Map();
  for (const run of runs) latestByReviewer.set(JSON.stringify([run.provider, run.profile]), run);
  return [...latestByReviewer.values()].filter((run) => ATTENTION_STATUSES.has(run.status));
}
function queueLabel(run) {
  return "Waiting on " + run.profile + " · Approx. position " + run.queue_position;
}
function dashboardRequests(data) {
  const active = new Map(data.live.map((run) => [run.request_id, run]));
  const finished = new Map(Object.entries(data.attempts || {}));
  return (data.requests || []).map((request) => ({
    ...request,
    runs: request.runs.map((run) => {
      const live = active.get(run.id);
      const result = finished.get(run.id);
      let status = run.status;
      if (live && isOutstanding(run)) status = live.status;
      if (status === "failure" && ["incomplete", "blocked"].includes(result?.result)) status = result.result;
      if (status === "complete" && result?.result === "reused") status = "reused";
      return { ...run, status, live, result };
    }),
  }));
}
function matchesRequest(request, query) {
  const terms = [request.repository, request.id, request.base, request.head,
    ...request.runs.flatMap((run) => [run.id, run.profile, providerName(run), attemptLabel(run.status), run.result?.result])]
    .join(" ").toLowerCase();
  return query.split(/\\s+/).every((term) => terms.includes(term));
}
function selectedReviewers() {
  return [...$("group-profiles").querySelectorAll("input:checked")].map((input) => input.value);
}
let groupReviewerDraft = new Set();
function reviewerDraftSelection() {
  if (DATA.setup?.ready && !DATA.settings_error) {
    const available = new Set(DATA.profiles.map((profile) => profile.name));
    groupReviewerDraft = new Set([...groupReviewerDraft].filter((profile) => available.has(profile)));
  }
  return new Set(groupReviewerDraft);
}
function rememberReviewerSelection() {
  groupReviewerDraft = new Set([...$("group-profiles").querySelectorAll("input:checked")].map((input) => input.value));
  updateReviewerSelection();
}
function updateReviewerSelection() {
  const selected = new Set(selectedReviewers());
  const full = DATA.profiles.filter((profile) => selected.has(profile.name) && profile.used >= profile.limit).length;
  let text = selected.size ? selected.size + (selected.size === 1 ? " reviewer selected." : " reviewers selected.")
    : "Choose one or more reviewers.";
  if (full) text += " " + full + (full === 1 ? " selected profile is" : " selected profiles are") + " at the hourly target."
    + ($("group-wait").checked ? " Fluffle will wait for an opening." : " Fluffle will still request each review.");
  const summary = $("group-selection");
  if (summary.textContent !== text) summary.textContent = text;
}
function renderReviewerPicker() {
  const wrap = $("group-profiles");
  const selected = reviewerDraftSelection();
  const byProvider = new Map();
  for (const profile of DATA.profiles) {
    if (!byProvider.has(profile.provider)) byProvider.set(profile.provider, []);
    byProvider.get(profile.provider).push(profile);
  }
  wrap.replaceChildren();
  for (const [provider, profiles] of byProvider) {
    const heading = node("h4", "reviewer-provider", providerName({provider}));
    heading.id = "group-provider-" + wrap.childElementCount;
    wrap.append(heading);
    for (const profile of profiles) {
      const row = node("label", "reviewer-choice");
      const input = node("input");
      input.type = "checkbox";
      input.value = profile.name;
      input.checked = selected.has(profile.name);
      const name = node("span", "reviewer-name", profile.name);
      name.id = "group-reviewer-name-" + profile.name;
      input.id = "group-reviewer-input-" + profile.name;
      input.setAttribute("aria-labelledby", name.id);
      const remaining = Math.max(0, profile.limit - profile.used);
      const availability = node("span", "reviewer-availability" + (remaining ? "" : " full"),
        remaining ? remaining + " of " + profile.limit + " slots free" : "Hourly target reached");
      availability.id = "group-reviewer-quota-" + profile.name;
      row.append(input, name, availability);
      let description = heading.id + " " + availability.id;
      if (profile.next_slot) {
        const next = node("span", "reviewer-next", "Next slot " + profile.next_slot);
        next.id = "group-reviewer-next-" + profile.name;
        row.append(next);
        description += " " + next.id;
      }
      input.setAttribute("aria-describedby", description);
      wrap.append(row);
    }
  }
  if (!DATA.profiles.length) {
    const empty = node("p", "muted small reviewer-empty", "No reviewers configured. ");
    const setup = node("a", "", "Open Provider setup");
    setup.href = "#setup-panel";
    empty.append(setup);
    wrap.append(empty);
  }
  $("group-submit").disabled = !DATA.profiles.length || groupSubmitting || Boolean(DATA.settings_error);
  updateReviewerSelection();
}
function renderAttempt(request, run, busy, forUpdate = false) {
  const row = node("li", "attempt-row");
  row.id = "attempt-" + run.id;
  row.dataset.reportAvailable = String(Boolean(SERVED && run.result?.report_inline));
  row.tabIndex = -1;
  const heading = node("div", "attempt-heading");
  heading.append(node("strong", "", reviewerLabel(run)), attemptPill(run.status));
  row.append(heading, node("div", "muted small", run.id));
  if (run.reason) row.append(node("p", "small attempt-note", run.reason));
  if (run.status === "waiting" && run.live) row.append(node("p", "small attempt-note", queueLabel(run.live)));
  const actions = node("div", "row-actions");
  let evidence;
  if (run.result) {
    const report = reportCell(run.result, "grouped");
    evidence = report.querySelector("details");
    const file = report.querySelector("a");
    if (file) {
      file.textContent = "Open original report file";
      actions.append(file);
    }
  }
  if (SERVED && (run.live || run.result || run.has_log)) actions.append(groupButton("Log", request.id, "log", run.id));
  if (GROUPED_ACTIONS && isOutstanding(run)) {
    const label = run.status === "pending" ? "Cancel pending attempt" : "Stop run";
    actions.append(groupButton(label, request.id, "stop", run.id));
  }
  if (GROUPED_ACTIONS && !isOutstanding(run) && run.retryable) {
    const inProgress = busy.has(JSON.stringify([run.provider, run.profile]));
    const expired = Boolean(request.input_expired_at);
    const label = expired ? "Retry unavailable: input expired"
      : inProgress ? "Retry after active run" : "Retry saved attempt";
    const retry = groupButton(label, request.id, "retry", run.id);
    retry.disabled = expired || inProgress || Boolean(DATA.settings_error);
    actions.append(retry);
  }
  if (run.retry_of) actions.append(requestLink("Previous attempt", "retry-" + run.id, request.id, run.retry_of));
  if (evidence) {
    evidence.open = evidenceOpenSelection.has(evidence.dataset.evidenceRun);
    actions.append(evidence);
  }
  if (actions.childElementCount) row.append(actions);
  if (SERVED && run.result?.report_inline && (!forUpdate || !reportReaders.has(run.id))) row.append(originalReport(run));
  else if (SERVED && run.result?.has_report && !run.result?.report_inline) {
    row.append(node("p", "muted small", "Original report is too large to display inline; open it from Fluffle’s report files."));
  } else if (!run.result?.has_report && run.status === "complete" && !run.result) {
    row.append(node("p", "muted small", "Waiting for the original report to appear."));
  } else if (run.result && run.result.has_report === undefined) {
    row.append(node("p", "muted small", "Loading attempt details…")); // sent once this request is open
  } else if (!run.result?.has_report && !isOutstanding(run)) {
    const pruned = run.result?.pruned?.includes("report");
    row.append(node("p", "muted small", pruned ? "Original report was pruned." : "No original report saved."));
  }
  return row;
}
const reportReaders = new Map();
function originalReport(run) {
  if (reportReaders.has(run.id)) return reportReaders.get(run.id);
  const detail = node("details", "report-reader");
  const summary = node("summary", "", "Read original report");
  summary.id = "original-report-" + run.id;
  summary.setAttribute("aria-label", "Read original report from " + reviewerLabel(run) + ", run " + run.id);
  const status = node("div", "muted small");
  status.setAttribute("role", "status");
  const content = node("pre");
  content.id = "original-report-text-" + run.id;
  content.tabIndex = 0;
  content.hidden = true;
  let fetching = false;
  detail.addEventListener("toggle", async () => {
    if (!detail.open) {
      if (!fetching && !content.hidden) {
        content.textContent = "";
        content.hidden = true;
      }
      return;
    }
    if (fetching || !content.hidden) return;
    fetching = true;
    status.textContent = "Loading original report…";
    const controller = new AbortController();
    let deadline;
    try {
      const responseBody = (async () => {
        const response = await fetch("/report/" + encodeURIComponent(run.id), {
          headers: {"X-Fluffle-Token": "__TOKEN__"}, cache: "no-store", signal: controller.signal,
        });
        if (!response.ok) throw new Error();
        return response.text();
      })();
      const timedOut = new Promise((resolve, reject) => {
        deadline = setTimeout(() => {
          controller.abort();
          reject(new Error("report read timed out"));
        }, 15000);
      });
      const report = await Promise.race([responseBody, timedOut]);
      if (!detail.open) {
        content.textContent = "";
        content.hidden = true;
        return;
      }
      content.textContent = report;
      content.hidden = false;
      status.textContent = "";
    } catch {
      status.textContent = "Could not load the report. Close and reopen it to retry.";
    } finally {
      clearTimeout(deadline);
      fetching = false;
    }
  });
  detail.append(summary, status, content);
  reportReaders.set(run.id, detail);
  return detail;
}
function savedLocation() {
  const parts = location.hash.split("/");
  return parts[0] === "#request" ? parts : null;
}
function renderGroups(allRequests = dashboardRequests(DATA)) {
  const wrap = $("groups");
  const query = $("group-search").value.trim().toLowerCase();
  const location = savedLocation();
  document.body.classList.toggle("request-page", Boolean(location));
  $("back-to-requests").hidden = !location;
  const progress = $("request-progress");
  progress.hidden = !location;
  $("new-request").hidden = !GROUPED_ACTIONS || Boolean(DATA.settings_error);
  $("group-form").hidden = !GROUPED_ACTIONS;
  $("group-panel").hidden = !location && !GROUPED_ACTIONS && !allRequests.length;
  for (const detail of wrap.querySelectorAll("details[data-evidence-run]")) saveGroupDisclosure(detail);
  if (location) {
    const request = allRequests.find((item) => item.id === location[1]);
    if (request) {
      const counts = new Map();
      for (const run of request.runs) counts.set(run.status, (counts.get(run.status) || 0) + 1);
      const status = [...counts].map(([key, count]) => count + " " + attemptLabel(key).toLowerCase()).join(" · ");
      if (progress.textContent !== status) progress.textContent = status;
      const current = wrap.querySelector("article[data-request]");
      if (current?.dataset.request === request.id) updateSavedRequestCard(current, request);
      else wrap.replaceChildren(renderSavedRequest(request));
    } else {
      progress.textContent = "";
      wrap.replaceChildren(node("p", "muted", "This saved request is unavailable."));
      reportReaders.clear();
    }
    return;
  }
  const requests = allRequests.filter((request) => matchesRequest(request, query));
  progress.textContent = "";
  wrap.replaceChildren();
  for (const request of requests) {
    const row = node("article", "card request-history-row");
    const identity = node("div");
    identity.append(requestLink(request.repository, "history", request.id), node("div", "muted small wrap", request.id));
    const statuses = node("div", "attempt-statuses");
    const counts = new Map();
    for (const run of request.runs) counts.set(run.status, (counts.get(run.status) || 0) + 1);
    for (const [status, count] of counts) statuses.append(attemptPill(status, count));
    row.append(identity, statuses);
    wrap.append(row);
  }
  if (!requests.length) wrap.append(node("p", "muted small", allRequests.length ? "No matching requests." : "No saved requests yet."));
}
function renderSavedRequest(request, forUpdate = false) {
  const card = node("article", "card");
  card.dataset.request = request.id;
  const heading = node("header", "request-header");
  const title = node("h2", "", request.repository);
  title.id = "saved-request-title";
  title.tabIndex = -1;
  const savedHead = "Saved HEAD " + request.head;
  const revisions = request.local ? savedHead : "Saved base " + request.base + " · " + savedHead;
  heading.append(title, node("p", "muted small wrap", "Request ID " + request.id),
    node("p", "request-input small", revisions));
  if (request.local) heading.append(node("p", "small", "Local edits against saved HEAD"));
  if (request.patch_sha256) heading.append(node("p", "request-input small", "Patch SHA-256 " + request.patch_sha256));
  if (request.input_expired_at) {
    const expired = node("p", "small attempt-note", "Input expired " + request.input_expired_at +
      ". Fluffle pruned the saved change, so Retry and Add are unavailable. Review the latest checkout instead.");
    expired.id = request.id + "-input-expired";
    heading.append(expired);
  }
  if (GROUPED_ACTIONS) {
    const latest = groupButton("Set up a review of the latest checkout", request.id, "latest");
    latest.disabled = pendingLatestChecks.has(request.id) || Boolean(DATA.settings_error);
    latest.dataset.checkout = request.repository;
    heading.append(latest);
  }
  card.append(heading);
  const runs = request.runs;
  const busy = new Set(runs.filter(isOutstanding).map((run) => JSON.stringify([run.provider, run.profile])));
  const attempts = node("ul", "attempt-list");
  attempts.setAttribute("aria-label", "Review attempts, newest first");
  for (const run of [...runs].reverse()) attempts.append(renderAttempt(request, run, busy, forUpdate));
  card.append(attempts);
  if (GROUPED_ACTIONS) {
    const actions = node("div", "saved-actions");
    actions.append(node("h3", "", "Review this saved change"),
      node("p", "muted small", "Retries and additional reviewers use the saved change and start without waiting."));
    const profiles = node("select");
    profiles.id = request.id + "-profile";
    profiles.dataset.profileChooser = request.id;
    profiles.setAttribute("aria-label", "Choose an additional reviewer");
    profiles.add(new Option("Choose reviewer", ""));
    const used = new Set(runs.filter((run) => isOutstanding(run) && run.provider !== "pr-agent").map((run) => run.profile));
    for (const profile of DATA.profiles) {
      if (!used.has(profile.name)) profiles.add(new Option(providerName(profile) + " · " + profile.name, profile.name));
    }
    const selected = groupProfileSelection.get(request.id);
    if ([...profiles.options].some((option) => option.value === selected && !option.disabled)) profiles.value = selected;
    const controls = node("div", "row-actions");
    if (!DATA.settings_error) {
      if (request.input_expired_at) {
        const add = groupButton("Add unavailable: input expired", request.id, "add");
        add.disabled = true;
        controls.append(add);
      } else if (profiles.options.length > 1) {
        controls.append(profiles, groupButton("Add reviewer to saved change", request.id, "add"));
      } else {
        const setup = node("a", "", "Set up another reviewer");
        setup.id = request.id + "-setup-reviewer";
        setup.href = "#setup-panel";
        controls.append(setup);
      }
    }
    if (busy.size) controls.append(groupButton("Stop outstanding runs", request.id, "stop"));
    const message = node("p", "muted small", groupActionMessages.get(request.id));
    message.id = request.id + "-action-status";
    message.setAttribute("role", "status");
    actions.append(controls, message);
    card.append(actions);
  }
  return card;
}
function updateAttemptRow(current, fresh, run) {
  const reader = current.querySelector(".report-reader");
  for (const child of [...current.childNodes]) if (child !== reader) child.remove();
  for (const child of [...fresh.childNodes]) current.insertBefore(child, reader);
  const reportAvailable = fresh.dataset.reportAvailable === "true";
  if (reader && !reportAvailable) {
    reader.remove();
    reportReaders.delete(run.id);
  }
  if (!reader && reportAvailable) current.append(originalReport(run));
  return current;
}
function updateSavedRequestCard(current, request) {
  const fresh = renderSavedRequest(request, true);
  current.querySelector("header")?.replaceWith(fresh.querySelector("header"));
  const attempts = current.querySelector(".attempt-list");
  const freshAttempts = fresh.querySelector(".attempt-list");
  const oldRows = new Map([...attempts.children].map((row) => [row.id, row]));
  const runsById = new Map(request.runs.map((run) => [run.id, run]));
  const addedRows = [];
  for (const row of [...freshAttempts.children]) {
    const existing = oldRows.get(row.id);
    if (existing) updateAttemptRow(existing, row, runsById.get(row.id.slice("attempt-".length)));
    else addedRows.push(row);
  }
  if (addedRows.length) attempts.prepend(...addedRows);
  const oldActions = current.querySelector(".saved-actions");
  const newActions = fresh.querySelector(".saved-actions");
  if (oldActions && newActions) oldActions.replaceWith(newActions);
  else if (oldActions) oldActions.remove();
  else if (newActions) current.append(newActions);
}
function saveGroupDisclosure(detail) {
  if (detail.matches("details[data-evidence-run]")) {
    if (detail.open) evidenceOpenSelection.add(detail.dataset.evidenceRun);
    else evidenceOpenSelection.delete(detail.dataset.evidenceRun);
  }
}
$("groups").addEventListener("toggle", (event) => saveGroupDisclosure(event.target), true);
let LOG = null; // the review whose live log is open: { id, title, offset, text, timer, ended }
function setLogStatus(text) { $("logs-status").textContent = text; }
function openLog(id, title, keepLog = false) {
  const opener = document.activeElement;
  closeLog();
  LOG = { id, title, offset: 0, text: "", timer: null, ended: false, opener, keepLog, busy: false };
  $("logs-title").textContent = title;
  $("logs-body").replaceChildren();
  setLogStatus("Connecting...");
  $("logs").classList.add("open");
  document.body.classList.add("logs-open");
  $("logs-close").focus();
  LOG.timer = setInterval(pollLog, 1500);
  pollLog();
}
function closeLog() {
  const closing = LOG;
  if (closing && closing.timer) clearInterval(closing.timer);
  LOG = null;
  $("logs").classList.remove("open");
  document.body.classList.remove("logs-open");
  if (closing) restoreFocus(closing);
}
// Return focus to the control that opened the panel. If a refresh replaced it, use the control for the same review.
function restoreFocus(panel) {
  let target = panel.opener;
  if (target && !target.isConnected && target.id) target = document.getElementById(target.id);
  if (!target && panel.opener?.id === "report-legacy-" + panel.id) target = $("count");
  if (!target || !target.isConnected) target = document.querySelector('button[data-id="' + CSS.escape(panel.id) + '"]');
  if (target && target.focus) target.focus();
}
// While the panel is open, Tab stays inside it, so no hidden control behind it can take focus.
function trapFocus(e) {
  const items = [...$("logs").querySelectorAll("button")];
  if (!items.length) return;
  const first = items[0], last = items[items.length - 1];
  if (!$("logs").contains(document.activeElement)) { e.preventDefault(); first.focus(); return; }
  if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
  else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
}
async function pollLog() {
  const current = LOG;
  if (!current || current.ended || current.busy) return; // one request at a time, so responses cannot overlap
  current.busy = true;
  try {
    await readLogChunk(current);
  } finally {
    current.busy = false;
  }
}
async function readLogChunk(current) {
  try {
    const res = await fetch("/api/log/" + encodeURIComponent(current.id) + "?offset=" + current.offset, { headers: {"X-Fluffle-Token": "__TOKEN__"}, cache: "no-store" });
    if (LOG !== current) return; // another review was opened meanwhile
    if (res.status === 409) {
      const data = await res.json().catch(() => ({}));
      if (LOG !== current) return;
      if (data.status === "starting") {
        setLogStatus("Starting...");
      } else {
        setLogStatus("Waiting for a free slot");
        if (!current.text) $("logs-body").textContent = "This review is queued. Output starts when its slot opens.";
      }
      return;
    }
    if (res.status === 404) {
      current.ended = true;
      clearInterval(current.timer);
      await loadReport(current);
      return;
    }
    if (!res.ok) throw new Error("status " + res.status);
    const data = await res.json();
    if (LOG !== current) return; // the panel changed while the body was read
    current.offset = data.offset;
    if (data.text) {
      const pre = $("logs-body");
      const stick = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 40;
      if (!current.text) pre.replaceChildren();
      current.text += data.text;
      pre.append(document.createTextNode(data.text));
      if (stick) pre.scrollTop = pre.scrollHeight;
    }
    if (data.done) {
      current.ended = true;
      clearInterval(current.timer);
      await loadReport(current);
      return;
    }
    setLogStatus("Live · " + current.text.split("\\n").length + " lines");
  } catch (err) {
    if (LOG === current) setLogStatus("Disconnected, retrying");
  }
}
const NAV_ROUTES = new Map([["#group-form", "nav-new"], ["#group-panel", "nav-history"], ["#request", "nav-history"],
  ["#setup-panel", "setup-link"]]);
function markNav(hash = location.hash) {
  const current = NAV_ROUTES.get(hash.split("/")[0]) || "nav-overview";
  for (const link of document.querySelectorAll("#nav-links a")) {
    if (link.id === current) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}
function setNavOpen(open) {
  $("nav-toggle").setAttribute("aria-expanded", String(open));
  $("rail").classList.toggle("open", open);
}
$("nav-toggle").addEventListener("click", () => setNavOpen($("nav-toggle").getAttribute("aria-expanded") !== "true"));
$("nav-links").addEventListener("click", (event) => { if (event.target.closest("a")) setNavOpen(false); });
function renderLocation() {
  noteNavigation();
  markNav();
  const saved = savedLocation();
  syncSettingsErrors(Boolean(saved));
  const currentId = $("groups").querySelector("article[data-request]")?.dataset.request;
  if (!saved || (currentId && currentId !== saved[1])) reportReaders.clear();
  if (SERVED && saved && currentId !== saved[1]) void refresh({afterAction: true}); // its attempts' details
  renderGroups();
  const target = saved
    ? (saved[2] && $("attempt-" + saved[2])) || $("saved-request-title") || $("back-to-requests")
    : ({ "#group-panel": $("group-search"), "#group-form": $("group-repo"), "#setup-panel": $("setup-heading") })[location.hash];
  if (target && !LOG) {
    target.scrollIntoView({block: "start"});
    target.focus({preventScroll: true});
  }
}
let navigationGeneration = 0;
let observedRoute = location.hash;
function noteNavigation() {
  if (location.hash !== observedRoute) {
    observedRoute = location.hash;
    navigationGeneration++;
  }
}
function openSavedRequest(requestId, runId) {
  const path = "#request/" + requestId + (runId ? "/" + runId : "");
  if (location.hash !== path) history.pushState(null, "", path);
  noteNavigation();
  if (!document.body.classList.contains("request-page") || !$("saved-request-title")
      || $("saved-request-title").closest("article").dataset.request !== requestId) {
    renderLocation();
    return;
  }
  const target = (runId && $("attempt-" + runId)) || $("saved-request-title");
  target.scrollIntoView({block: "start"});
  target.focus({preventScroll: true});
}
window.addEventListener("hashchange", renderLocation);
// Changing the hash would leave a saved request view, so move focus without navigating.
$("skip-link").addEventListener("click", (event) => {
  event.preventDefault();
  const main = $("main");
  main.focus({preventScroll: true});
  main.scrollIntoView({block: "start"});
});
$("overview").addEventListener("click", (event) => {
  const link = event.target.closest("button[data-open-request]");
  if (link) {
    openSavedRequest(link.dataset.openRequest, link.dataset.openRun);
    return;
  }
  const stop = event.target.closest("button[data-stop]");
  if (stop) { stopReview(stop.dataset.stop, stop.dataset.groupedRequest); return; }
  const log = event.target.closest("button[data-log]");
  if (log) openLog(log.dataset.log, log.dataset.title, log.dataset.grouped === "true");
});

// Actions. Every request carries ACTION_HEADER, which a cross-site page cannot send without a preflight.
function act(text) { $("action-msg").textContent = text; }
function actCheckout(text) { $("checkout-msg").textContent = text; }
// signal is optional; callers that pass none get the same request as before.
async function api(path, body, signal) {
  const res = await fetch(path, {
    method: "POST",
    headers: { "X-Fluffle": "1", "X-Fluffle-Token": "__TOKEN__", "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
    cache: "no-store",
    signal,
  });
  let data = {};
  try { data = await res.json(); } catch (err) { data = {}; }
  if (!res.ok) {
    const error = new Error(data.error || ("status " + res.status));
    error.savedRequestId = data.saved ? data.request_id : null;
    throw error;
  }
  return data;
}
async function reportGroupActionError(err, showStatus) {
  if (err.savedRequestId) {
    showStatus(err.message + " Refreshing the saved request.");
    const refreshed = await refresh({afterAction: true});
    showStatus(refreshed ? err.message
      : err.message + " The displayed request may be out of date.");
  } else showStatus(err.message);
}
async function stopReview(id, groupedRequest) {
  const status = (text) => { $("live-status").textContent = text; };
  status("Stopping " + id + "...");
  try {
    const path = groupedRequest
      ? "/api/requests/" + encodeURIComponent(groupedRequest) + "/stop/" + encodeURIComponent(id)
      : "/api/stop/" + encodeURIComponent(id);
    const data = await api(path);
    if (groupedRequest || data.attempt) {
      const attempt = data.attempt || data[id];
      status(attempt ? stopAttemptMessage(id, attempt) : "The attempt is no longer active.");
    } else if (data.cancel_requested) {
      status("Cancellation requested for the queued review.");
    } else {
      status("Stopped (" + data.stopped + "). Check Finished runs for its result.");
    }
  } catch (err) {
    status("Could not stop: " + err.message);
  }
  await refresh({afterAction: true});
}
function stopAttemptMessage(id, attempt) {
  const run = "Run " + id + ". ";
  const current = "Current status is " + attempt.status + ".";
  if (!attempt.stop_requested) return run + current;
  if (attempt.docker_confirmed === true) return run + "Stop requested. Docker confirmed the stop. " + current;
  if (attempt.docker_confirmed === false) {
    return run + "Stop requested. Docker has not confirmed the stop. " + current;
  }
  // Only a local review has no container of its own to confirm.
  if (attempt.status === "running") return run + "Stop requested. The local review is stopping. " + current;
  return run + "Stop requested. The attempt stopped before Docker started.";
}
function stopResultsMessage(results) {
  const entries = Object.entries(results || {});
  if (!entries.length) return "No outstanding runs.";
  return entries.map(([id, attempt]) => stopAttemptMessage(id, attempt)).join(" ");
}
async function launchOutcome(id) {
  try {
    const res = await fetch("/api/launch/" + encodeURIComponent(id), { headers: {"X-Fluffle-Token": "__TOKEN__"}, cache: "no-store" });
    if (res.status === 404) return { status: "unknown" };
    if (res.ok) return await res.json();
  } catch {
    // A transient failure should only retry the status request.
  }
  return { status: "retry" };
}
async function startReview(repo, profile, fallbackProfile = null, exactRepo = false, reviewArgs = []) {
  act("Starting " + repo + "...");
  let launch = "";
  let expectedCheckout = null;
  const checkGeneration = suggestGeneration;
  try {
    const body = {repo};
    if (reviewArgs.length) body.review_args = reviewArgs;
    if (exactRepo) body.exact_repo = true;
    const expected = fallbackProfile?.input === repo ? fallbackProfile : fallbackProfile === true
      ? {canonicalPath: checkedRepository?.canonicalPath} : null;
    expectedCheckout = expected?.canonicalPath || null;
    if (DATA.setup?.root) body.expected_root = DATA.setup.root;
    if (expected?.canonicalPath) body.expected_checkout = expected.canonicalPath;
    if (profile) body.profile = profile;
    if (fallbackProfile?.profile) {
      body.fallback_profile = fallbackProfile.profile;
      body.fallback_checkout = fallbackProfile.canonicalPath;
    }
    launch = (await api("/api/start", body)).launch || "";
  } catch (err) {
    act("Not started: " + err.message);
    if (err.message.startsWith("The selected checkout changed")
        && suggestGeneration === checkGeneration
        && $("start-repo").value === repo
        && checkedRepository?.input === repo
        && checkedRepository.canonicalPath === expectedCheckout) {
      checkedRepository = null;
      ownerSuggestion = null;
      if (explicitProfile === null) {
        if (autoProfile && $("start-profile").value === autoProfile) $("start-profile").value = "";
        autoProfile = "";
        autoProfileSource = "";
      }
      startRootNeedsCheck = true;
      $("start-btn").disabled = true;
      $("start-check").hidden = false;
      actCheckout("The selected checkout changed. Check the repository again before starting.");
    }
    refresh();
    return;
  }
  void refresh({afterAction: true});
  // Wait for the runner to confirm admission before calling this started.
  for (let attempt = 0; attempt < 150 && launch; attempt++) {
    await new Promise((resolve) => setTimeout(resolve, 2000));
    const data = await launchOutcome(launch);
    if (data.status === "accepted") {
      act("Started " + repo + ". It appears under Active now.");
      return;
    }
    if (data.status === "refused") {
      act("Not started: " + (data.error || "the runner refused it"));
      await refresh({afterAction: true});
      return;
    }
    if (data.status === "finished") {
      act(data.ok ? "Finished " + repo + ". It appears under Finished runs."
        : "Failed: " + repo + ". " + (data.error || "See Finished runs."));
      await refresh({afterAction: true});
      return;
    }
    if (data.status === "unknown") break;
  }
  // No verdict arrived (the record expired or polling timed out), so do not claim the review started.
  act("Could not confirm that " + repo + " started. Check Active now and Finished runs.");
}
function fillRepos() {
  const list = $("repo-options"), sel = $("start-profile");
  const nextRoot = DATA.setup?.root || "";
  if (lastStartRoot && nextRoot !== lastStartRoot && $("start-repo").value.trim()) {
    suggestGeneration++;
    checkedRepository = null;
    ownerSuggestion = null;
    startRootNeedsCheck = true;
    $("start-btn").disabled = true;
    $("start-check").hidden = false;
    if (explicitProfile === null && autoProfile && sel.value === autoProfile) sel.value = "";
    autoProfile = "";
    autoProfileSource = "";
    actCheckout("Repository root changed. Check the checkout again before starting.");
  }
  lastStartRoot = nextRoot;
  const repos = [...new Set(DATA.profiles.flatMap((p) => p.repos))].sort();
  let requestedAutomaticProfile = null;
  if (explicitProfile === null && autoProfileSource) {
    const repo = $("start-repo").value;
    const repoKey = checkedRepository?.input === repo ? checkedRepository.key : repo;
    const mapped = DATA.profiles.find((profile) => profile.repos.includes(repoKey))?.name || "";
    if (mapped) {
      autoProfile = mapped;
      autoProfileSource = "mapping";
      requestedAutomaticProfile = mapped;
    } else if (ownerSuggestion?.input === repo) {
      autoProfile = ownerSuggestion.profile;
      autoProfileSource = "suggestion";
      requestedAutomaticProfile = ownerSuggestion.profile;
    } else if (autoProfileSource === "mapping" && autoProfile) {
      autoProfile = "";
      autoProfileSource = "";
      requestedAutomaticProfile = "";
    }
  }
  list.replaceChildren();
  for (const r of repos) list.append(new Option(r, r.startsWith("~") ? "./" + r : r));
  const current = explicitProfile !== null
    ? DATA.profiles.some((profile) => profile.name === explicitProfile) ? explicitProfile : ""
    : requestedAutomaticProfile === null ? sel.value : requestedAutomaticProfile;
  sel.replaceChildren(new Option("Mapped profile", ""));
  for (const p of DATA.profiles) sel.add(new Option(p.name, p.name));
  if (current && DATA.profiles.some((profile) => profile.name === current)) sel.value = current;
  $("start-panel").hidden = !SERVED;
  updateStartButton();
}
$("start-btn").addEventListener("click", () => {
  const repo = $("start-repo").value;
  if (DATA.settings_error) {
    updateStartButton();
    actCheckout("Settings could not be read. Restore the settings file before starting.");
    return;
  }
  if (!repo.trim()) { act("Type a repository path first."); return; }
  if (startRootNeedsCheck) {
    actCheckout("Repository root changed. Check the checkout again before starting.");
    return;
  }
  if (checkedRepository?.input !== repo || checkedRepository?.root !== (DATA.setup?.root || "")) {
    $("start-btn").disabled = true;
    $("start-check").hidden = false;
    actCheckout("Check the current repository path before starting.");
    return;
  }
  if (explicitProfile && !DATA.profiles.some((profile) => profile.name === explicitProfile)) {
    act("Reviewer " + explicitProfile + " is no longer available. Choose another reviewer or select Mapped profile.");
    return;
  }
  const selected = $("start-profile").value || null;
  if (explicitProfile !== null) startReview(repo, selected, checkedRepository?.input === repo ? true : null);
  else if (autoProfileSource === "suggestion" && ownerSuggestion?.input === repo
      && ownerSuggestion.canonicalPath === checkedRepository?.canonicalPath && checkedRepository?.input === repo) {
    startReview(repo, null, {
      profile: selected, canonicalPath: checkedRepository?.canonicalPath, input: checkedRepository?.input,
    });
  } else startReview(repo, null, checkedRepository?.input === repo ? true : null);
});
$("start-repo").addEventListener("keydown", (e) => {
  if (e.key !== "Enter") return;
  e.preventDefault();
  if (startRootNeedsCheck) void suggestProfile();
  else $("start-btn").click();
});
// Pre-select the profile the GitHub owner suggests. A suggestion never overrides an explicit
// choice, and a response only applies to the path that asked for it.
let suggestTimer = null;
let suggestGeneration = 0;
let autoProfile = "";
let autoProfileSource = "";
let checkedRepository = null;
let ownerSuggestion = null;
let explicitProfile = null;
let lastStartRoot = "";
let startRootNeedsCheck = false;
function updateStartButton() {
  const repo = $("start-repo").value;
  const checkoutIsCurrent = checkedRepository?.input === repo
    && checkedRepository?.root === (DATA.setup?.root || "");
  $("start-btn").disabled = Boolean(DATA.settings_error) || startRootNeedsCheck || !checkoutIsCurrent;
}
async function inspectRepository(repo) {
  const observation = settingsObservation;
  const controller = new AbortController();
  let deadline;
  try {
    const timedOut = new Promise((_resolve, reject) => {
      deadline = setTimeout(() => {
        reject(new Error("repository inspection timed out"));
        controller.abort();
      }, 15000);
    });
    const response = (async () => {
      const res = await fetch("/api/suggest?repo=" + encodeURIComponent(repo), {
        headers: {"X-Fluffle-Token": "__TOKEN__"}, cache: "no-store", signal: controller.signal,
      });
      if (!res.ok) throw new Error("Could not check the repository.");
      return res.json();
    })();
    response.catch(() => {}); // an inspection abandoned at the deadline must not report an unhandled rejection
    const data = await Promise.race([response, timedOut]);
    data.request_observation = observation;
    reconcileRepositoryObservation(data);
    return data;
  } finally {
    clearTimeout(deadline);
  }
}
async function suggestProfile(retries = 0) {
  const repo = $("start-repo").value;
  const generation = ++suggestGeneration;
  if (!repo.trim()) return;
  try {
    const data = await inspectRepository(repo);
    if (generation !== suggestGeneration || repo !== $("start-repo").value) return;
    if (data.root && data.root !== (DATA.setup?.root || "")) {
      checkedRepository = null;
      ownerSuggestion = null;
      startRootNeedsCheck = true;
      $("start-btn").disabled = true;
      $("start-check").hidden = false;
      actCheckout("Repository root changed. Check the checkout again before starting.");
      return;
    }
    if (!data.valid) {
      checkedRepository = null;
      ownerSuggestion = null;
      if (autoProfile && $("start-profile").value === autoProfile) $("start-profile").value = "";
      autoProfile = "";
      autoProfileSource = "";
      $("start-btn").disabled = true;
      $("start-check").hidden = false;
      actCheckout(data.reason || "This checkout could not be validated.");
      return;
    }
    if (data.stale && explicitProfile === null) {
      if (autoProfile && $("start-profile").value === autoProfile) $("start-profile").value = "";
      autoProfile = "";
      autoProfileSource = "";
      ownerSuggestion = null;
      actCheckout(data.reason);
      const refreshed = retries < 2 && await refresh({afterAction: true});
      if (refreshed && generation === suggestGeneration && repo === $("start-repo").value) {
        await suggestProfile(retries + 1);
      }
      return;
    }
    checkedRepository = {input: repo, key: data.repository, canonicalPath: data.canonical_path, root: data.root};
    startRootNeedsCheck = false;
    $("start-btn").disabled = Boolean(DATA.settings_error);
    $("start-check").hidden = true;
    if (data.profile && explicitProfile === null) {
      autoProfile = data.profile;
      autoProfileSource = "mapping";
      $("start-profile").value = data.profile;
      actCheckout("Mapped reviewer " + data.profile + ". " + data.reason);
      return;
    }
    actCheckout("Checkout is valid. Choose a reviewer while Fluffle checks its optional owner suggestion.");
    const refreshGeneration = settingsRefreshGeneration;
    let suggestion;
    try {
      suggestion = await inspectOwnerSuggestion(data.canonical_path);
    } catch {
      if (generation === suggestGeneration && repo === $("start-repo").value) {
        actCheckout("Checkout is valid. Owner suggestion is unavailable; choose a reviewer manually.");
      }
      return;
    }
    if (generation !== suggestGeneration || repo !== $("start-repo").value) return;
    if (data.root && data.root !== (DATA.setup?.root || "")) {
      checkedRepository = null;
      ownerSuggestion = null;
      startRootNeedsCheck = true;
      $("start-btn").disabled = true;
      $("start-check").hidden = false;
      actCheckout("Repository root changed. Check the checkout again before starting.");
      return;
    }
    if (suggestion.valid === false) {
      checkedRepository = null;
      ownerSuggestion = null;
      startRootNeedsCheck = true;
      $("start-btn").disabled = true;
      $("start-check").hidden = false;
      actCheckout(suggestion.reason || "The checkout is no longer valid. Check it again.");
      return;
    }
    if (suggestion.canonical_path !== data.canonical_path) return;
    // A poll can drop the suggested profile while the lookup is in flight, so check the name against the list now.
    const ownerProfile = suggestion.profile && DATA.profiles.some((profile) => profile.name === suggestion.profile)
      ? suggestion.profile : null;
    const currentMapping = DATA.profiles.find((profile) => profile.repos.includes(data.repository))?.name || null;
    if (currentMapping) {
      ownerSuggestion = null;
      autoProfile = currentMapping;
      autoProfileSource = "mapping";
      if (explicitProfile === null) $("start-profile").value = currentMapping;
      actCheckout("Mapped reviewer " + currentMapping + ".");
      return;
    } else if (suggestion.mapping) {
      ownerSuggestion = null;
      if (autoProfileSource === "mapping") {
        autoProfile = "";
        autoProfileSource = "";
        if (explicitProfile === null) $("start-profile").value = "";
      }
      if (refreshGeneration !== settingsRefreshGeneration) {
        // A refresh newer than the owner lookup no longer shows this mapping.
        actCheckout("Repository mapping changed. Choose a reviewer or check the checkout again.");
        return;
      }
      if (suggestion.profile && explicitProfile === null) {
        autoProfile = suggestion.profile;
        autoProfileSource = "mapping";
        $("start-profile").value = suggestion.profile;
      }
      actCheckout("Mapped reviewer " + (suggestion.profile || "selected") + ".");
      return;
    } else if (ownerProfile && explicitProfile === null) {
      ownerSuggestion = {input: repo, profile: ownerProfile, canonicalPath: suggestion.canonical_path};
      autoProfile = ownerProfile;
      autoProfileSource = "suggestion";
      $("start-profile").value = ownerProfile;
    }
    actCheckout(suggestion.profile
      ? (ownerProfile ? "Suggested profile " + ownerProfile + ". " : "No owner profile is available. ") + suggestion.reason
      : suggestion.reason);
  } catch (err) {
    if (generation === suggestGeneration && repo === $("start-repo").value) {
      checkedRepository = null;
      ownerSuggestion = null;
      if (autoProfile && $("start-profile").value === autoProfile) $("start-profile").value = "";
      autoProfile = "";
      autoProfileSource = "";
      $("start-btn").disabled = true;
      $("start-check").hidden = false;
      actCheckout("Could not check the repository.");
    }
  }
}
$("start-check").addEventListener("click", () => { void suggestProfile(); });
async function inspectOwnerSuggestion(repo) {
  const controller = new AbortController();
  let deadline;
  try {
    const timedOut = new Promise((_resolve, reject) => {
      deadline = setTimeout(() => {
        reject(new Error("owner suggestion timed out"));
        controller.abort();
      }, 15000);
    });
    const response = (async () => {
      const res = await fetch("/api/owner-suggest?repo=" + encodeURIComponent(repo), {
        headers: {"X-Fluffle-Token": "__TOKEN__"}, cache: "no-store", signal: controller.signal,
      });
      if (!res.ok) throw new Error("Owner suggestion is unavailable.");
      return res.json();
    })();
    response.catch(() => {}); // an inspection abandoned at the deadline must not report an unhandled rejection
    return await Promise.race([response, timedOut]);
  } finally {
    clearTimeout(deadline);
  }
}
$("start-repo").addEventListener("input", () => {
  actCheckout("");
  $("start-btn").disabled = true;
  $("start-check").hidden = false;
  suggestGeneration++;
  clearTimeout(suggestTimer);
  if (explicitProfile === null && autoProfile && $("start-profile").value === autoProfile) {
    $("start-profile").value = ""; // the old automatic pick belonged to the old path
  }
  autoProfile = "";
  autoProfileSource = "";
  checkedRepository = null;
  ownerSuggestion = null;
  suggestTimer = setTimeout(suggestProfile, 400);
});
let repoCheck = null;
let setupCheck = 0;
let settingsObservation = 0;
let settingsRefreshGeneration = 0;
const checkingSignIn = new Set();
const signInResults = new Map();
function fillSetupProfiles(select, placeholder, preferred) {
  const value = select.value || preferred;
  const labels = DATA.profiles.map((profile) => [profile.name, providerName(profile) + " · " + profile.name]);
  const list = JSON.stringify(labels);
  if (select.dataset.profiles !== list) {
    select.dataset.profiles = list;
    select.replaceChildren(new Option(placeholder, ""));
    for (const [name, label] of labels) select.add(new Option(label, name));
    select.value = labels.some(([name]) => name === value) ? value : "";
  }
  if (!select.value && preferred && labels.some(([name]) => name === preferred)) select.value = preferred;
}
let pendingProfileSelection = "";
function reconcileRepositoryObservation(data) {
  data.observedAt = data.request_observation;
  data.generation = settingsRefreshGeneration;
  const mapping = DATA.profiles.find((profile) => profile.repos.includes(data.repository))?.name || null;
  if (mapping !== (data.mapping || null)) {
    data.stale = true;
    data.reason = "Settings changed while checking this repository. Check it again before saving.";
  }
  return data;
}
function reconcileCheckedMapping(check, displayedMapping, saving, observation, root) {
  if (check?.rootStale) return check;
  if (check && !saving && check.root !== root) {
    check.stale = true;
    check.rootStale = true;
    return check;
  }
  if (check && !saving && observation === check.observedAt && Number(check.generation || 0) < settingsRefreshGeneration) {
    check.stale = check.mapping !== displayedMapping;
    check.generation = settingsRefreshGeneration;
  } else if (check && !saving && observation > check.observedAt) {
    if (check.awaitingRefresh) {
      check.stale = check.mapping !== displayedMapping;
      check.awaitingRefresh = false;
    } else {
      check.stale = check.mapping !== displayedMapping;
    }
    check.observedAt = observation;
  }
  return check;
}
function acknowledgeCheckedMapping(check, profile, currentRoot = check.root) {
  const rootStale = check.root !== currentRoot;
  return {...check, profile, mapping: profile, stale: rootStale, rootStale};
}
function reportStaleMappingSave(check) {
  if (repoCheck !== check) {
    $("action-msg").textContent = "Mapping saved for " + check.repository + "; the current repository check is unchanged.";
    return true;
  }
  return false;
}
function renderSetup() {
  const lastUsage = DATA.last_usage;
  $("review-policy").textContent = (DATA.review_policy || "") + (lastUsage ? " Last run: " + lastUsage : "");
  $("setup-root-form").hidden = DATA.setup.ready || Boolean(DATA.settings_error);
  $("setup-configured").hidden = !DATA.setup.ready || Boolean(DATA.settings_error);
  $("setup-sign-in").hidden = !Object.keys(DATA.setup.profiles).length;
  $("setup-first-run").hidden = DATA.profiles.length > 0 || Boolean(DATA.settings_error);
  $("setup-root-display").textContent = "Repository root " + DATA.setup.root;
  const setup = $("setup-panel"), overview = $("overview");
  if (!DATA.profiles.length && setup.nextElementSibling !== overview) overview.before(setup);
  const pendingAvailable = DATA.profiles.some((profile) => profile.name === pendingProfileSelection);
  fillSetupProfiles($("setup-auth-profile"), "Choose a CodeRabbit profile",
    pendingAvailable ? pendingProfileSelection : DATA.profiles[0]?.name);
  if (pendingAvailable) {
    $("setup-auth-profile").value = pendingProfileSelection;
    $("setup-profile-status").textContent = "CodeRabbit profile " + pendingProfileSelection + " added.";
    pendingProfileSelection = "";
  }
  if (repoCheck) {
    const mapped = DATA.profiles.find((profile) => profile.repos.includes(repoCheck.repository))?.name || null;
    const wasStale = repoCheck.stale;
    const awaitingRefresh = repoCheck.awaitingRefresh;
    repoCheck = reconcileCheckedMapping(
      repoCheck, mapped, $("setup-map-form").dataset.saving === "true", DATA.settings_observation || 0,
      DATA.setup.root
    );
    if (awaitingRefresh && !repoCheck.stale) {
      $("setup-map-status").textContent = "Saved mapping for " + repoCheck.repository + ".";
      $("setup-status").textContent = repoCheck.repository + " uses CodeRabbit · " + repoCheck.mapping + " as its default reviewer.";
    } else if (awaitingRefresh && repoCheck.stale) {
      $("setup-map-status").textContent = "Mapping saved, but another change was detected. Check the repository again.";
    } else if (!wasStale && repoCheck.stale) {
      $("setup-status").textContent = repoCheck.repository + " mapping changed since it was checked. Check the repository again before saving.";
    } else if (wasStale && !repoCheck.stale) {
      $("setup-status").textContent = repoCheck.repository + (repoCheck.mapping
        ? " uses CodeRabbit · " + repoCheck.mapping + " as its default reviewer."
        : " has no default reviewer.");
    }
  }
  fillSetupProfiles($("setup-map-profile"), "Choose a default reviewer", repoCheck?.profile);
  showSignIn();
  updateMappingControls();
}
function showSignIn() {
  const profile = $("setup-auth-profile").value;
  const command = DATA.setup.profiles[profile];
  $("setup-login-command").textContent = command || "";
  $("setup-login-copy").disabled = !command;
  $("setup-auth-check").disabled = !command || checkingSignIn.has(profile);
  const status = signInResults.get(profile) || "";
  if ($("setup-auth-status").textContent !== status) $("setup-auth-status").textContent = status;
}
$("setup-auth-profile").addEventListener("change", showSignIn);
$("setup-login-copy").addEventListener("click", async () => {
  const profile = $("setup-auth-profile").value;
  let message;
  try {
    await navigator.clipboard.writeText($("setup-login-command").textContent);
    message = "Login command copied for " + profile + ".";
  } catch {
    message = "Select and copy the login command above.";
  }
  signInResults.set(profile, message);
  showSignIn();
});
$("setup-auth-check").addEventListener("click", async () => {
  const profile = $("setup-auth-profile").value;
  checkingSignIn.add(profile);
  signInResults.set(profile, "Checking CodeRabbit sign-in for " + profile + "…");
  showSignIn();
  let message;
  try {
    const result = await api("/api/setup/status", {profile});
    signInState.set(profile, Boolean(result.signed_in));
    renderProfiles();
    message = "CodeRabbit · " + profile + (result.signed_in ? " is signed in." : " sign-in could not be confirmed. Run the login command above.");
  } catch (err) {
    message = err.message;
  }
  checkingSignIn.delete(profile);
  signInResults.set(profile, message);
  showSignIn();
});
async function saveSetup(event, action, body, status, onSaved, isCurrent = () => true) {
  event.preventDefault();
  const submit = event.currentTarget.querySelector('button[type="submit"]');
  if (submit.disabled) return;
  submit.disabled = true;
  status.textContent = "Saving…";
  // A stalled POST must not leave the form locked. The server may still finish the write, so a timeout
  // reports the save as unconfirmed and refreshes settings instead of claiming success or failure.
  const SETUP_SAVE_TIMEOUT_MS = 15000;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), SETUP_SAVE_TIMEOUT_MS);
  try {
    let response;
    try {
      response = await api("/api/setup/" + action, body, controller.signal);
    } finally {
      clearTimeout(timer);
    }
    const refreshed = await refresh({afterAction: true});
    const handled = onSaved(refreshed, response);
    if (!refreshed && handled !== false && isCurrent()) {
      if (action === "profile") pendingProfileSelection = body.profile;
      const label = action === "root" ? "Repository root" : action === "profile" ? "Profile" : "Mapping";
      status.textContent = label + " saved. Waiting for the dashboard to refresh its settings.";
    }
  } catch (err) {
    if (controller.signal.aborted) {
      await refresh({afterAction: true});
      if (isCurrent()) status.textContent = "The save could not be confirmed. Check the settings below before you try again.";
    } else if (isCurrent()) status.textContent = err.message;
  } finally {
    submit.disabled = false;
    updateMappingControls();
  }
}
$("setup-root-form").addEventListener("submit", (event) => saveSetup(event, "root",
  {root: $("setup-root").value}, $("setup-root-status"), (refreshed, saved) => {
    if (!refreshed) return true;
    if (!DATA.setup?.ready || DATA.setup.root !== saved.root) {
      const message = "The repository root is no longer current. Select it again.";
      if (DATA.setup?.ready) {
        // The root form is hidden once settings are ready, so announce the conflict where it is visible.
        $("setup-root-status").textContent = "";
        $("setup-profile-status").textContent = message;
        $("setup-profile-name").focus();
      } else {
        $("setup-root-status").textContent = message;
        $("setup-root").focus();
      }
      return false;
    }
    $("setup-profile-name").focus();
    return true;
  }));
$("setup-profile-form").addEventListener("submit", (event) => {
  const profile = $("setup-profile-name").value.trim();
  const status = $("setup-profile-status");
  const draft = $("setup-profile-name").value;
  return saveSetup(event, "profile", {profile, limit: $("setup-profile-limit").valueAsNumber}, status, () => {
    if (!DATA.profiles.some((item) => item.name === profile)) {
      pendingProfileSelection = profile;
      status.textContent = "Profile was saved, but current settings no longer contain it.";
      return;
    }
    if ($("setup-profile-name").value === draft) $("setup-profile-name").value = "";
    $("setup-auth-profile").value = profile;
    showSignIn();
    status.textContent = "CodeRabbit profile " + profile + " added.";
    $("setup-auth-profile").focus();
  });
});
function resetSetupCheck() {
  setupCheck++;
  repoCheck = null;
  $("setup-check").disabled = false;
  $("setup-status").textContent = "";
  $("setup-map-status").textContent = "";
  updateMappingControls();
}
function updateMappingControls() {
  $("setup-map-form").hidden = !repoCheck;
  $("setup-use").hidden = !GROUPED_ACTIONS || !repoCheck;
  $("setup-use").disabled = !GROUPED_ACTIONS || !repoCheck || !!repoCheck?.stale
    || repoCheck?.root !== DATA.setup.root || repoCheck?.request_eligible === false;
  $("setup-map-profile").disabled = !repoCheck?.mapping_eligible || !!repoCheck?.stale;
  $("setup-map").disabled = !repoCheck?.mapping_eligible || !!repoCheck?.stale || !$("setup-map-profile").value || $("setup-map-profile").value === repoCheck?.mapping
    || $("setup-map-form").dataset.saving === "true";
  $("setup-map").textContent = repoCheck?.mapping ? "Change default reviewer" : "Save repository mapping";
}
function showRepositoryCheck() {
  const check = repoCheck;
  $("setup-status").textContent = check.stale
    ? check.repository + " mapping changed since it was checked. Check the repository again before saving."
    : !check.request_eligible ? check.repository + " cannot be used in a saved request. " + check.request_reason
    : check.repository + (check.mapping
    ? " uses CodeRabbit · " + check.mapping + " as its default reviewer."
    : check.mapping_eligible ? " has no default reviewer. " + check.reason : " cannot be mapped. " + check.mapping_reason)
    + (DATA.profiles.length ? "" : " Add a CodeRabbit profile to map this checkout.");
  $("setup-map-profile").value = check.profile || "";
  updateMappingControls();
}
$("setup-repo").addEventListener("input", resetSetupCheck);
$("setup-map-profile").addEventListener("change", updateMappingControls);
$("setup-repo-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const repo = $("setup-repo").value;
  resetSetupCheck();
  const check = setupCheck;
  const status = $("setup-status");
  const checkedRoot = DATA.setup.root;
  if (!repo.trim()) {
    status.textContent = "Enter a local Git checkout.";
    return;
  }
  $("setup-check").disabled = true;
  status.textContent = "Checking repository…";
  try {
    const data = await inspectRepository(repo);
    if (check !== setupCheck) return;
    if (data.valid) {
      data.input = repo;
      data.root = data.root || checkedRoot;
      data.stale = false;
      reconcileRepositoryObservation(data);
      if (data.root !== checkedRoot || data.root !== DATA.setup.root) {
        data.stale = true;
        data.rootStale = true;
      }
      repoCheck = data;
      showRepositoryCheck();
      $("setup-map-profile").focus();
    } else {
      status.textContent = data.reason;
    }
  } catch {
    if (check === setupCheck) status.textContent = "Could not check the repository. Try again.";
  } finally {
    if (check === setupCheck) $("setup-check").disabled = false;
  }
});
$("setup-map-form").addEventListener("submit", async (event) => {
  if (!repoCheck) { event.preventDefault(); return; }
  const check = repoCheck;
  const form = event.currentTarget;
  form.dataset.saving = "true";
  const profile = $("setup-map-profile").value;
  const status = $("setup-map-status");
  const pending = saveSetup(event, "mapping", {
    repo: check.input,
    profile, previous: check.mapping, canonical_path: check.canonical_path,
    repository: check.repository,
  }, status, (refreshed) => {
    if (reportStaleMappingSave(check)) return;
    repoCheck = acknowledgeCheckedMapping(check, profile, DATA.setup.root);
    repoCheck.observedAt = DATA.settings_observation || settingsObservation;
    if (!refreshed) {
      repoCheck.stale = true;
      repoCheck.awaitingRefresh = true;
    } else {
      const displayed = DATA.profiles.find((item) => item.repos.includes(check.repository))?.name || null;
      if (displayed !== profile) repoCheck.stale = true;
    }
    showRepositoryCheck();
    status.textContent = !refreshed
      ? "Mapping saved. Waiting for the dashboard to refresh its settings."
      : repoCheck.stale
        ? "Mapping saved, but another change was detected. Check the repository again."
        : "Saved mapping for " + check.repository + ".";
    (GROUPED_ACTIONS ? $("setup-use") : $("setup-map-profile")).focus();
  }, () => repoCheck === check);
  await pending;
  delete form.dataset.saving;
  updateMappingControls();
});
function resetNewRequestDraft() {
  groupDraftId++;
  groupDraftRoot = DATA.setup?.root || "";
  $("group-form").reset();
  groupReviewerDraft.clear();
  for (const input of $("group-profiles").querySelectorAll("input")) input.checked = false;
  syncGroupScope();
  $("group-status").textContent = "";
  updateReviewerSelection();
}
function newRequestDraftHasContent() {
  return Boolean($("group-repo").value.trim() || $("group-base").value.trim()
    || selectedReviewers().length || groupReviewerDraft.size || $("group-local").checked
    || $("group-untracked").checked || $("group-wait").checked);
}
function newRequestPathError(repo, canonicalPath) {
  const lineBreak = /[\\r\\n\\v\\f\\x1c-\\x1e\\x85\\u2028\\u2029]/;
  return lineBreak.test(repo) || lineBreak.test(canonicalPath)
    ? "This checkout path contains a line break and cannot be entered in a new request."
    : "";
}
function setUpNewRequest(repo, canonicalPath = repo, expectedRepository = repo) {
  const pathError = newRequestPathError(repo, canonicalPath);
  if (pathError) {
    $("group-status").textContent = pathError;
    return false;
  }
  if (newRequestDraftHasContent() && !window.confirm("Replace the current unsaved review request?")) return false;
  resetNewRequestDraft();
  const input = canonicalPath;
  exactCheckoutDraft = {input, canonicalPath, expectedRepository};
  $("group-repo").value = input;
  if (location.hash !== "#group-form") history.pushState(null, "", "#group-form");
  noteNavigation();
  renderLocation();
  return true;
}
$("setup-use").addEventListener("click", () => setUpNewRequest(
  repoCheck.canonical_path, repoCheck.canonical_path, repoCheck.repository
));
$("new-request").addEventListener("click", () => $("group-repo").focus({preventScroll: true}));
$("nav-new").addEventListener("click", () => $("group-repo").focus({preventScroll: true}));
$("start-profile").addEventListener("change", () => {
  explicitProfile = $("start-profile").value;
  autoProfile = "";
});
$("logs-close").addEventListener("click", closeLog);
document.addEventListener("keydown", (e) => {
  if (!LOG) return;
  if (e.key === "Escape") closeLog();
  else if (e.key === "Tab") trapFocus(e);
});

async function loadReport(panel) {
  if (panel.keepLog) {
    if (!panel.text) $("logs-body").textContent = "No retained log is available for this attempt.";
    setLogStatus("Finished · log");
    return;
  }
  try {
    // The live files disappear just before the history row is written. Retry a missing
    // report briefly so that gap is not shown as "no report".
    for (let attempt = 0; attempt < 5; attempt++) {
      const res = await fetch("/report/" + encodeURIComponent(panel.id), { headers: {"X-Fluffle-Token": "__TOKEN__"}, cache: "no-store" });
      if (LOG !== panel) return; // the panel was closed or replaced meanwhile
      if (res.ok) {
        const text = await res.text();
        if (LOG !== panel) return; // the panel changed while the report was read
        $("logs-body").textContent = text;
        setLogStatus("Finished · report");
        return;
      }
      if (res.status !== 404) break;
      if (attempt < 4) await new Promise((resolve) => setTimeout(resolve, 400));
      if (LOG !== panel) return;
    }
    if (panel.text) {
      setLogStatus("Finished · no report file, log above is all that was captured");
    } else {
      $("logs-body").textContent = "No output was saved for this review.";
      setLogStatus("Finished");
    }
  } catch (err) {
    if (LOG === panel) setLogStatus("Could not load the report");
  }
}
async function openReport(id, title, opener = document.activeElement) {
  closeLog();
  LOG = { id, title, offset: 0, text: "", timer: null, ended: true, opener };
  $("logs-title").textContent = title;
  $("logs-body").textContent = "Loading...";
  setLogStatus("Report");
  $("logs").classList.add("open");
  document.body.classList.add("logs-open");
  $("logs-close").focus();
  await loadReport(LOG);
}
async function copyPanel(btn) {
  const text = $("logs-body").textContent;
  try {
    await navigator.clipboard.writeText(text);
  } catch (err) {
    const range = document.createRange();
    range.selectNodeContents($("logs-body"));
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
    document.execCommand("copy");
  }
  btn.textContent = "Copied";
  setTimeout(() => { btn.textContent = "Copy"; }, 1500);
}
$("logs-copy").addEventListener("click", (e) => copyPanel(e.currentTarget));

const SORT = { key: "started", dir: -1 };
const SORT_FIELDS = { started: "started", profile: "profile", repository: "repository", branch: "branch", result: "result", exit: "exit_code" };
function sortRows(rows) {
  const field = SORT_FIELDS[SORT.key];
  return rows.slice().sort((a, b) => {
    const x = a[field] ?? "", y = b[field] ?? "";
    const bothNumbers = x !== "" && y !== "" && !isNaN(Number(x)) && !isNaN(Number(y));
    const cmp = bothNumbers ? Number(x) - Number(y) : String(x).localeCompare(String(y));
    return cmp * SORT.dir;
  });
}
function updateSortArrows() {
  for (const th of document.querySelectorAll("th[data-sort]")) {
    const active = th.dataset.sort === SORT.key;
    th.dataset.dir = active ? String(SORT.dir) : "";
    if (active) th.setAttribute("aria-sort", SORT.dir === 1 ? "ascending" : "descending");
    else th.removeAttribute("aria-sort");
  }
}
function setSort(key) {
  SORT.dir = SORT.key === key ? -SORT.dir : 1;
  SORT.key = key;
  updateSortArrows();
  showRuns(0);
}
for (const th of document.querySelectorAll("th[data-sort]")) {
  th.addEventListener("click", () => setSort(th.dataset.sort));
  th.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); setSort(th.dataset.sort); } });
}
updateSortArrows();

$("f-profile").addEventListener("change", (e) => { filters.profile = e.target.value; showRuns(0); });
$("f-result").addEventListener("change", (e) => { filters.result = e.target.value; showRuns(0); });
$("f-q").addEventListener("input", (e) => { filters.q = e.target.value; showRuns(0); });
$("runs-prev").addEventListener("click", () => showRuns(runPage - 1));
$("runs-next").addEventListener("click", () => showRuns(runPage + 1));
// A history entry stores only the repository key, not the checkout it ran against. Resolve the key under the
// current root, show that checkout, and start only the checkout the person confirmed.
async function rerunReview(repo, profile, reviewArgs = [], hasSavedScope = true) {
  act("Checking " + repo + "...");
  let check;
  try {
    const res = await fetch("/api/suggest?repo=" + encodeURIComponent(repo), {headers: {"X-Fluffle-Token": "__TOKEN__"}, cache: "no-store"});
    if (!res.ok) throw new Error("Could not check the repository.");
    check = await res.json();
  } catch (err) {
    act("Not started: " + err.message);
    return;
  }
  if (!check.valid) { act("Not started: " + check.reason); return; }
  if (check.root !== DATA.setup?.root) {
    act("Repository root changed. Check the checkout again before starting.");
    return;
  }
  const scopeDescription = hasSavedScope ? "the saved review scope" : "default scope (no saved scope was recorded)";
  if (!window.confirm("Run " + repo + " again using " + scopeDescription + " on this checkout: " + check.canonical_path + "?")) {
    act("Not started.");
    return;
  }
  startReview(repo, profile, {input: repo, canonicalPath: check.canonical_path}, true, reviewArgs);
}
$("runs").addEventListener("click", (e) => {
  const again = e.target.closest("button[data-repo]");
  if (again) {
    let scope = [];
    try { scope = JSON.parse(again.dataset.scope || "[]"); } catch (_) { scope = []; }
    rerunReview(again.dataset.repo, again.dataset.profile || undefined, scope, again.dataset.hasSavedScope === "true");
    return;
  }
  const b = e.target.closest("button[data-id]");
  if (b) openReport(b.dataset.id, b.dataset.title, b);
});
$("group-search").addEventListener("input", () => renderGroups());
$("group-profiles").addEventListener("change", rememberReviewerSelection);
$("group-wait").addEventListener("change", updateReviewerSelection);
function syncGroupScope() {
  const local = $("group-local").checked;
  $("group-base").disabled = local;
  $("group-base").required = !local;
  $("group-untracked").disabled = !local;
  if (!local) $("group-untracked").checked = false;
}
$("group-local").addEventListener("change", syncGroupScope);
let groupSubmitting = false;
let groupDraftId = 0;
let groupDraftRoot = DATA.setup?.root || "";
let exactCheckoutDraft = null;
function invalidateGroupDraft(event) {
  groupDraftId++;
  if (event?.type === "input" && event.target?.id === "group-repo" && DATA.setup?.root) {
    groupDraftRoot = DATA.setup.root;
  }
  if (groupSubmitting) $("group-status").textContent = "Earlier draft is still saving; current draft is separate.";
}
$("group-form").addEventListener("input", invalidateGroupDraft);
$("group-form").addEventListener("change", invalidateGroupDraft);
$("group-repo").addEventListener("input", () => { exactCheckoutDraft = null; });
$("group-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const submit = $("group-submit");
  if (submit.disabled) return;
  const profiles = selectedReviewers();
  const message = $("group-status");
  const draftId = groupDraftId;
  if (!profiles.length) {
    message.textContent = "Choose at least one reviewer to start the request.";
    $("group-profiles").querySelector("input")?.focus();
    return;
  }
  groupSubmitting = true;
  submit.disabled = true;
  message.textContent = "Saving request…";
  try {
    const exact = exactCheckoutDraft?.input === $("group-repo").value;
    const local = $("group-local").checked;
    const data = await api("/api/requests", {
      repo: exact
        ? (exactCheckoutDraft.expectedRepository.startsWith("~")
          ? "./" + exactCheckoutDraft.expectedRepository : exactCheckoutDraft.expectedRepository)
        : $("group-repo").value,
      base: local ? undefined : $("group-base").value.trim(),
      profiles,
      local,
      include_untracked: $("group-untracked").checked,
      wait: $("group-wait").checked,
      expected_root: groupDraftRoot || undefined,
      exact_repo: exact,
      expected_checkout: exact ? exactCheckoutDraft.canonicalPath : undefined,
    });
    if (draftId === groupDraftId) {
      message.replaceChildren(requestLink("Open saved request " + data.request.id, "saved", data.request.id));
      $("group-wait").checked = false;
      updateReviewerSelection();
    } else {
      message.textContent = "Earlier draft saved as " + data.request.id + "; current draft is unchanged.";
    }
    await refresh({afterAction: true});
  } catch (err) {
    if (err.savedRequestId) {
      const earlierDraft = draftId !== groupDraftId;
      message.replaceChildren(
        requestLink((earlierDraft ? "Open earlier saved request " : "Open saved request ") + err.savedRequestId,
          "saved", err.savedRequestId),
        document.createTextNode((earlierDraft ? "Earlier draft was saved, but " : "It was saved, but ")
          + "its review worker could not launch: " + err.message)
      );
      await refresh({afterAction: true});
    } else if (draftId === groupDraftId) message.textContent = err.message;
    else message.textContent = "Earlier draft could not be saved: " + err.message + "; current draft is unchanged.";
  } finally {
    groupSubmitting = false;
    submit.disabled = !DATA.profiles.length;
  }
});
$("group-status").addEventListener("click", (event) => {
  const link = event.target.closest("button[data-open-request]");
  if (link) openSavedRequest(link.dataset.openRequest);
});
$("groups").addEventListener("change", (event) => {
  const {profileChooser} = event.target.dataset;
  if (profileChooser) groupProfileSelection.set(profileChooser, event.target.value);
});
$("groups").addEventListener("click", async (event) => {
  const previous = event.target.closest("button[data-open-request]");
  if (previous) {
    openSavedRequest(previous.dataset.openRequest, previous.dataset.openRun);
    return;
  }
  const report = event.target.closest("button[data-id]");
  if (report) { openReport(report.dataset.id, report.dataset.title); return; }
  const button = event.target.closest("button[data-group]");
  if (!button) return;
  const { group, action, run } = button.dataset;
  if (action === "log") { openLog(run, "Run " + run, true); return; }
  if (action === "latest") {
    const repo = button.dataset.checkout;
    const rootAtStart = DATA.setup?.root || "";
    const draftAtStart = groupDraftId;
    const routeAtStart = location.hash;
    const navigationAtStart = navigationGeneration;
    if (pendingLatestChecks.has(group)) return;
    pendingLatestChecks.add(group);
    button.disabled = true;
    try {
      const inspectionPath = repo.startsWith("~") ? "./" + repo : repo;
      const check = await inspectRepository(inspectionPath);
      if (DATA.settings_error) {
        throw new Error("Dashboard settings became invalid. Fix the settings file before setting up a review.");
      }
      if (draftAtStart !== groupDraftId || routeAtStart !== location.hash
          || navigationAtStart !== navigationGeneration) return;
      if (!check.valid) throw new Error(check.reason || "The checkout is no longer available.");
      if ((check.repository !== repo && !check.same_checkout) || check.root !== rootAtStart || (DATA.setup?.root || "") !== rootAtStart) {
        throw new Error("The repository root changed. Check this checkout again before starting a request.");
      }
      const pathError = newRequestPathError(repo, check.canonical_path);
      if (pathError) {
        const message = "Could not check the latest checkout: " + pathError;
        groupActionMessages.set(group, message);
        const status = $(group + "-action-status");
        if (status) status.textContent = message;
        return;
      }
      setUpNewRequest(check.canonical_path, check.canonical_path, check.repository);
    } catch (err) {
      if (draftAtStart === groupDraftId && routeAtStart === location.hash
          && navigationAtStart === navigationGeneration) {
        groupActionMessages.set(group, "Could not check the latest checkout: " + err.message);
        const status = $(group + "-action-status");
        if (status) status.textContent = groupActionMessages.get(group);
      }
    } finally {
      pendingLatestChecks.delete(group);
      restoreLatestButtons(group);
    }
    return;
  }
  const profile = $(group + "-profile")?.value || "";
  const showStatus = (text) => {
    groupActionMessages.set(group, text);
    const message = $(group + "-action-status");
    if (message) message.textContent = text;
  };
  if (action === "add" && !profile) { showStatus("Choose a reviewer."); return; }
  const path = "/api/requests/" + encodeURIComponent(group) + "/" + action;
  const actionKey = JSON.stringify([group, action, run, action === "add" ? profile : null]);
  if (pendingGroupActions.has(actionKey)) return;
  pendingGroupActions.add(actionKey);
  try {
    const result = await api(path + (run ? "/" + encodeURIComponent(run) : ""), action === "add" ? {profile} : {});
    if (action === "stop") {
      showStatus(stopResultsMessage(result));
    } else {
      if (action === "add" && groupProfileSelection.get(group) === profile) groupProfileSelection.delete(group);
      showStatus("Saved attempt " + result.runs[0].id);
    }
    await refresh({afterAction: true});
  } catch (err) {
    await reportGroupActionError(err, showStatus);
  } finally {
    pendingGroupActions.delete(actionKey);
  }
});

// An answer holds attempt details only for the request that was open when it was asked for. Keep the ones that
// arrived before, so that switching between requests does not close an open report.
function withKnownDetails(data, known = {}) {
  for (const [id, run] of Object.entries(data.attempts || {})) {
    if (run.has_report === undefined && known[id]) data.attempts[id] = {...known[id], ...run};
  }
  return data;
}
let refreshInFlight = null;
let refreshRequested = false;
let refreshActionWaiters = [];
// The index is append-only, even after pruning. Count all runs, independent of the current page or filters.
let notifyEnabled = false;
function setNotifications(enabled, message) {
  notifyEnabled = enabled;
  $("notify").setAttribute("aria-pressed", String(enabled));
  $("notify").textContent = enabled ? "Turn off notifications" : "Notify when reviews finish";
  $("notify-status").textContent = message;
}
function setupNotifications() {
  if (typeof Notification !== "function") return;
  $("notify-controls").hidden = false;
  const button = $("notify");
  button.onclick = async () => {
    if (notifyEnabled) return setNotifications(false, "");
    button.disabled = true;
    try {
      const permission = await Notification.requestPermission();
      if (permission === "granted") setNotifications(true, "On for this tab");
      else setNotifications(false, permission === "denied" ? "Blocked in browser settings" : "Permission needed");
    } catch {
      setNotifications(false, "Notifications unavailable");
    } finally {
      button.disabled = false;
    }
  };
}
function notifyFinished(count) {
  if (!notifyEnabled || !(count > 0)) return;
  try {
    if (Notification.permission !== "granted") return setNotifications(false, "Permission needed");
    // The system can show this on a lock screen. Keep all repository and account details in the dashboard.
    new Notification(count === 1 ? "Fluffle review finished" : count + " Fluffle reviews finished");
  } catch {
    setNotifications(false, "Notifications unavailable");
  }
}

function performRefresh() {
  if (refreshInFlight) return refreshInFlight;
  const work = (async () => {
    let succeeded = false;
    let settingsConfirmed = false;
    while (refreshRequested) {
      refreshRequested = false;
      const waiters = refreshActionWaiters.splice(0);
      const observation = ++settingsObservation;
      const controller = new AbortController();
      const choices = runChoices, anchor = historyAnchor();
      let deadline;
      try {
        const response = (async () => {
          const res = await fetch("/api/data?" + historyQuery(), { headers: {"X-Fluffle-Token": "__TOKEN__"}, cache: "no-store", signal: controller.signal });
          if (!res.ok) throw new Error("status " + res.status);
          return res.json();
        })();
        const timedOut = new Promise((resolve, reject) => {
          deadline = setTimeout(() => {
            controller.abort();
            reject(new Error("dashboard refresh timed out"));
          }, 15000);
        });
        const answer = await Promise.race([response, timedOut]);
        const kept = historyAnchor();
        // Ask again when the person asked for other runs meanwhile, or moved focus to a run this answer would remove.
        if (choices !== runChoices
            || (kept && kept !== anchor && !answer.runs.some((run) => run.request_id === kept))) {
          refreshActionWaiters.unshift(...waiters);
          refreshRequested = true;
          continue;
        }
        const finished = answer.summary?.total - DATA.summary?.total;
        DATA = withKnownDetails(answer, DATA.attempts);
        notifyFinished(finished);
        DATA.settings_observation = observation;
        runPage = DATA.history.page;
        runPageChosen = false;
        settingsRefreshGeneration++;
        succeeded = true;
        settingsConfirmed = !DATA.settings_error;
        $("mode-dot").classList.add("live");
        $("mode-text").textContent = "Live";
        renderAll();
      } catch (err) {
        succeeded = false;
        $("mode-dot").classList.remove("live");
        $("mode-text").textContent = "Disconnected, retrying";
      } finally {
        clearTimeout(deadline);
      }
      for (const resolve of waiters) resolve(succeeded && settingsConfirmed);
    }
    return succeeded && settingsConfirmed;
  })();
  refreshInFlight = work;
  const clear = () => {
    if (refreshInFlight === work) refreshInFlight = null;
    if (refreshRequested) void performRefresh();
  };
  void work.then(clear, clear);
  return work;
}
function refresh({afterAction = false} = {}) {
  if (afterAction) {
    const result = new Promise((resolve) => refreshActionWaiters.push(resolve));
    refreshRequested = true;
    void performRefresh();
    return result;
  }
  if (refreshInFlight) return refreshInFlight;
  refreshRequested = true;
  return performRefresh();
}
if (SERVED) {
  $("setup-link").hidden = $("setup-panel").hidden = false;
  $("mode-dot").classList.add("live");
  $("mode-text").textContent = "Live";
  setupNotifications();
  setInterval(refresh, 4000);
  setInterval(tickElapsed, 1000);
} else {
  $("mode-text").textContent = "Snapshot (run dashboard --serve for live updates)";
}
$("rail-note").textContent = (SERVED ? "Local only · " + location.host : "Read-only snapshot")
  + ". Reports and logs render as plain text.";
renderAll();
markNav();
if (savedLocation()) {
  renderLocation();
  if (SERVED) void refresh({afterAction: true}); // the first page holds no attempt details
}
</script>
</body>
</html>
"""

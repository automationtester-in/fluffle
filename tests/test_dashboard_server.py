"""The dashboard's HTTP handler: request checks, the start, stop, suggest and log endpoints, and reports."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlencode

from fluffle import dashboard, docker, onboard, policy, review
from fluffle import grouped as grouped_review
from fluffle.config import Config, ConfigError
from fluffle.gitenv import git_checkout_environment
from fluffle.request_store import RequestStore
from fluffle.state import DASHBOARD_REQUEST_ID_ENV, RUNS_HEADER, file_lock, utc_iso
from tests.support import Workspace, toml_settings
from tests.test_request_store import git

# Node runs the dashboard JavaScript in a subprocess. Hosted Windows runners can take several seconds
# just to start it under load, so the limit only catches a hang.
NODE_TIMEOUT = 60


class Server:
    """A dashboard on a free port, served in a thread for the length of one test."""

    def __init__(
        self,
        test: unittest.TestCase,
        ws: Workspace,
        command_prefix=None,
        docker_context=None,
        grouped=None,
        config=None,
        state_dir_override=None,
        docker_context_override=False,
    ) -> None:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.server = dashboard.serve(
            config if config is not None else ws.config(),
            ws.state,
            __import__("datetime").UTC,
            self.port,
            docker_context=docker_context,
            command_prefix=command_prefix,
            grouped=grouped,
            state_dir_override=state_dir_override,
            docker_context_override=docker_context_override,
        )
        self.token = self.server.dashboard_token
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()

        def stop() -> None:
            self.server.shutdown()
            self.server.server_close()

        test.addCleanup(stop)

    def request(self, method: str, path: str, *, body: bytes | None = None, headers: dict | None = None):
        is_page = method == "GET" and path.split("?", 1)[0] in ("/", "/index.html")
        if is_page and "token=" not in path:
            path += ("&" if "?" in path else "?") + "token=" + self.token
        defaults = {"X-Fluffle-Token": self.token}
        if method == "POST":
            defaults.update({"Origin": self.base, "Sec-Fetch-Site": "same-origin"})
        with contextlib.closing(HTTPConnection("127.0.0.1", self.port, timeout=5)) as client:
            client.connect()
            # Let the full dashboard page fit in the loopback receive buffer on busy CI hosts.
            client.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512 * 1024)
            client.request(method, path, body=body, headers={**defaults, **(headers or {})})
            with client.getresponse() as resp:
                return resp.status, resp.read()

    def post(self, path: str, payload=None, *, raw: bytes | None = None, host: str | None = None):
        body = raw if raw is not None else json.dumps(payload if payload is not None else {}).encode()
        headers = {"X-Fluffle": "1", "Content-Type": "application/json"}
        if host is not None:
            headers["Host"] = host
        return self.request("POST", path, body=body, headers=headers)


class RequestChecksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.srv = Server(self, self.ws, command_prefix=["python3"])

    def test_post_from_a_foreign_host_is_refused(self) -> None:
        status, body = self.srv.request("POST", "/api/start", headers={"Host": "evil.example:1", "X-Fluffle": "1"})
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["error"], "forbidden")

    def test_post_without_the_header_is_refused(self) -> None:
        status, body = self.srv.request("POST", "/api/start")
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(body)["error"], "missing action header")

    def test_a_refusal_reads_the_body_instead_of_resetting_the_connection(self) -> None:
        """Closing with an unread body resets the connection, and on Windows the client can lose the answer."""
        body = b"x" * (dashboard.MAX_BODY_BYTES + 1)
        token = f"X-Fluffle: 1\r\nX-Fluffle-Token: {self.srv.token}\r\n"
        origin = f"Origin: {self.srv.base}\r\nSec-Fetch-Site: same-origin\r\n"
        for headers, status in (("", 403), ("X-Fluffle: 1\r\n", 403), (token, 403), (token + origin, 413)):
            with (
                self.subTest(headers=headers),
                socket.create_connection(("127.0.0.1", self.srv.port), timeout=5) as client,
            ):
                head = f"POST /api/start HTTP/1.1\r\nHost: 127.0.0.1:{self.srv.port}\r\nContent-Length: {len(body)}\r\n"
                client.sendall(f"{head}{headers}\r\n".encode() + body)
                reply = b""
                while chunk := client.recv(4096):
                    reply += chunk
                self.assertTrue(reply.startswith(f"HTTP/1.0 {status} ".encode()), reply[:80])
                # Linux delivers the answer despite a reset, so look for the reset itself.
                client.sendall(b"y")

    def test_a_refused_body_that_never_arrives_does_not_hold_the_connection(self) -> None:
        with (
            mock.patch.object(dashboard, "DISCARD_SECONDS", 0.1),
            socket.create_connection(("127.0.0.1", self.srv.port), timeout=5) as client,
        ):
            head = f"POST /api/start HTTP/1.1\r\nHost: 127.0.0.1:{self.srv.port}\r\nContent-Length: 9\r\n\r\n"
            client.sendall(head.encode())
            reply = b""
            while chunk := client.recv(4096):
                reply += chunk
        self.assertIn(b"missing action header", reply)

    def test_an_idle_connection_is_dropped_and_the_server_keeps_answering(self) -> None:
        self.assertEqual(self.srv.server.RequestHandlerClass.timeout, dashboard.HANDLER_TIMEOUT_SECONDS)
        self.assertEqual(dashboard.HANDLER_TIMEOUT_SECONDS, 30)
        with mock.patch.object(dashboard, "HANDLER_TIMEOUT_SECONDS", 0.2):
            quick = Server(self, self.ws)
        with socket.create_connection(("127.0.0.1", quick.port), timeout=10) as idle:
            # A partial request line, then silence: the handler gives up instead of waiting forever.
            idle.sendall(b"GET /api/data HTTP/1.1\r\n")
            started = time.monotonic()
            try:
                closed = idle.recv(1024)
            except (ConnectionResetError, ConnectionAbortedError):  # Windows may reset instead of closing
                closed = b""
            self.assertEqual(closed, b"")
            self.assertLess(time.monotonic() - started, 5)
        status, _body = quick.request("GET", "/api/data")
        self.assertEqual(status, 200)

    def test_missing_dashboard_token_blocks_pages_apis_and_reports(self) -> None:
        get_paths = (
            "/?token=",
            "/index.html?token=",
            "/api/data",
            "/api/requests",
            "/api/suggest",
            "/api/owner-suggest",
            "/api/log/unimportant",
            "/api/launch/unimportant",
            "/report/unimportant",
        )
        post_paths = (
            "/api/start",
            "/api/setup/status",
            "/api/requests",
            "/api/requests/unimportant/retry/unimportant",
            "/api/stop/unimportant",
        )
        for method, path in [("GET", path) for path in get_paths] + [("POST", path) for path in post_paths]:
            with self.subTest(method=method, path=path):
                headers = {"X-Fluffle-Token": ""}
                if method == "POST":
                    headers["X-Fluffle"] = "1"
                status, _ = self.srv.request(
                    method,
                    path,
                    body=b"{}" if method == "POST" else None,
                    headers=headers,
                )
                self.assertEqual(status, 403)

    def test_post_rejects_an_invalid_token_and_cross_origin_metadata(self) -> None:
        for headers in (
            {"X-Fluffle-Token": "wrong-token"},
            {"X-Fluffle-Token": "é"},
            {"Origin": "http://elsewhere.example"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": ""},
        ):
            with self.subTest(headers=headers):
                status, _ = self.srv.request(
                    "POST",
                    "/api/start",
                    body=b"{}",
                    headers={"X-Fluffle": "1", **headers},
                )
                self.assertEqual(status, 403)

    def test_non_ascii_page_token_is_forbidden(self) -> None:
        status, _ = self.srv.request("GET", "/?token=%C3%A9")
        self.assertEqual(status, 403)

    def test_dashboard_page_embeds_the_launch_token_and_tokenized_url_opens(self) -> None:
        status, body = self.srv.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(self.srv.token.encode(), body)
        self.assertTrue(self.srv.token)

    def test_launch_token_does_not_replace_literal_text_in_dashboard_data(self) -> None:
        html = dashboard.render_html({"label": "__TOKEN__"}, served=True, dashboard_token=self.srv.token)
        data = html.split("let DATA = ", 1)[1].split(";", 1)[0]
        self.assertIn("__TOKEN__", data)
        self.assertNotIn(self.srv.token, data)

    def test_bad_content_length_is_a_bad_request(self) -> None:
        status, _ = self.srv.request("POST", "/api/start", headers={"X-Fluffle": "1", "Content-Length": "abc"})
        self.assertEqual(status, 400)

    def test_negative_content_length_is_a_bad_request(self) -> None:
        status, _ = self.srv.request("POST", "/api/start", headers={"X-Fluffle": "1", "Content-Length": "-1"})
        self.assertEqual(status, 400)

    def test_oversized_body_is_refused(self) -> None:
        with socket.create_connection(("127.0.0.1", self.srv.port), timeout=5) as conn:
            conn.sendall(
                (
                    "POST /api/start HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{self.srv.port}\r\n"
                    "X-Fluffle: 1\r\n"
                    f"X-Fluffle-Token: {self.srv.token}\r\n"
                    f"Origin: {self.srv.base}\r\n"
                    "Sec-Fetch-Site: same-origin\r\n"
                    f"Content-Length: {dashboard.MAX_BODY_BYTES + 1}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
            )
            response = conn.recv(4096)
        self.assertIn(b" 413 ", response.split(b"\r\n", 1)[0])

    def test_body_must_be_utf8_json_object(self) -> None:
        self.assertEqual(self.srv.post("/api/start", raw=b"\xff\xfe")[0], 400)
        self.assertEqual(self.srv.post("/api/start", raw=b"{not json")[0], 400)
        self.assertEqual(self.srv.post("/api/start", raw=b"[1, 2]")[0], 400)

    def test_empty_body_counts_as_an_empty_object(self) -> None:
        status, body = self.srv.request("POST", "/api/start", headers={"X-Fluffle": "1"})
        self.assertEqual(status, 400)  # repo is missing, but the body itself was accepted
        self.assertIn(b"repo is required", body)

    def test_unknown_post_path_is_not_found(self) -> None:
        status, _ = self.srv.post("/api/unknown", {})
        self.assertEqual(status, 404)

    def test_contained_checkout_rejects_unresolvable_candidates(self) -> None:
        with mock.patch.object(Path, "resolve", side_effect=RuntimeError("symlink loop")):
            self.assertFalse(dashboard._contained_checkout(Path("projects/app"), Path(".")))

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_resolved_contained_checkout_checks_git_metadata_on_the_resolved_path(self) -> None:
        checkout = (self.ws.root / "projects/app").resolve()
        alias = self.ws.root / "projects/alias"
        alias.symlink_to(checkout, target_is_directory=True)
        with mock.patch.object(dashboard, "_is_git_checkout", return_value=True) as is_checkout:
            self.assertEqual(dashboard._resolved_contained_checkout(alias, self.ws.root), checkout)
        is_checkout.assert_called_once_with(checkout)

    def test_checkout_comparison_returns_false_if_path_disappears(self) -> None:
        path = Path("projects/app")
        self.assertTrue(dashboard._matches_checkout(path, str(path.resolve())))
        with mock.patch.object(Path, "resolve", side_effect=OSError("checkout disappeared")):
            self.assertFalse(dashboard._matches_checkout(path, str(path)))

    def test_dashboard_reads_run_history_before_request_metadata(self) -> None:
        from datetime import UTC

        ws = Workspace(self)
        order = []
        with (
            mock.patch.object(ws.state, "read_runs", side_effect=lambda: order.append("history") or []),
            mock.patch.object(
                dashboard, "request_metadata", side_effect=lambda *_a, **_k: order.append("requests") or []
            ),
        ):
            dashboard.collect(ws.config(), ws.state, UTC)
        self.assertEqual(order, ["history", "requests"])

    def test_report_inline_availability_respects_size_and_missing_files(self) -> None:
        self.assertEqual(dashboard._report_state(None), "unavailable")
        with tempfile.TemporaryDirectory() as temporary:
            report = Path(temporary) / "report.txt"
            report.write_bytes(b"1234")
            with mock.patch.object(dashboard, "MAX_REPORT_BYTES", 4):
                self.assertEqual(dashboard._report_state(report), "available")
            with mock.patch.object(dashboard, "MAX_REPORT_BYTES", 3):
                self.assertEqual(dashboard._report_state(report), "oversized")
            self.assertEqual(dashboard._report_state(Path(temporary)), "unavailable")
            report.unlink()
            self.assertEqual(dashboard._report_state(report), "unavailable")

    def test_dashboard_poll_survives_report_root_resolution_failure(self) -> None:
        config = self.ws.config()
        original_resolve = Path.resolve

        def resolve(path, *args, **kwargs):
            if path == self.ws.state.data_dir:
                raise OSError("state directory unavailable")
            return original_resolve(path, *args, **kwargs)

        with mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve):
            data = dashboard.collect(config, self.ws.state, UTC, recover_requests=False)
        self.assertEqual(data["runs"], [])

    def test_poll_report_resolution_uses_one_fresh_containment_root(self) -> None:
        report = self.ws.state.data_dir / "team-a" / "report.txt"
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text("current", encoding="utf-8")
        root = self.ws.state.data_dir.resolve()
        self.assertEqual(dashboard._resolved_report_path(self.ws.state, "data/team-a/report.txt", root), report)
        outside = self.ws.root / "outside.txt"
        outside.write_text("private", encoding="utf-8")
        self.assertIsNone(dashboard._resolved_report_path(self.ws.state, "outside.txt", root))
        self.assertIsNone(dashboard._resolved_report_path(self.ws.state, "", root))
        self.assertIsNone(self.ws.state.report_file("missing.txt"))
        with mock.patch.object(Path, "resolve", side_effect=OSError("unavailable")):
            self.assertIsNone(dashboard._resolved_report_path(self.ws.state, "missing.txt", root))
        with mock.patch.object(Path, "resolve", side_effect=RuntimeError("root cannot resolve")):
            self.assertIsNone(dashboard._resolved_report_path(self.ws.state, "missing.txt", None))

    def test_unknown_get_path_is_not_found(self) -> None:
        status, _ = self.srv.request("GET", "/nope")
        self.assertEqual(status, 404)

    def test_index_page_is_served_with_a_nonce(self) -> None:
        status, body = self.srv.request("GET", "/index.html")
        self.assertEqual(status, 200)
        self.assertIn(b"<title>Fluffle</title>", body)
        self.assertIn(b"<h1>Reviews</h1>", body)
        self.assertIn(b'<span class="brand">fluffle<i>.</i></span>', body)

    def test_index_renders_active_stop_controls_when_settings_are_invalid(self) -> None:
        self.ws.state.mark_running(
            "20261205T000000Z-1-1",
            {
                "profile": "team-a",
                "repository": "projects/app",
                "status": "running",
                "started_at_utc": utc_iso(time.time()),
            },
        )
        with mock.patch.object(dashboard, "parse_config", side_effect=ConfigError("invalid config")):
            status, body = self.srv.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Fix the settings file: invalid config", body)
        self.assertIn(b"20261205T000000Z-1-1", body)
        self.assertIn(b"#settings-error{grid-column:1/-1}", body)
        self.assertIn(b"Provider setup", body)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_degraded_live_renderer_keeps_stop_control_for_active_review(self) -> None:
        code = dashboard._TEMPLATE.split("function renderLive(attempts)", 1)[1].split("function renderOverview", 1)[0]
        harness = r"""
const assert = require("node:assert/strict");
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; this.textContent = ""; }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
}
const elements = {live: new Element("ul"), "live-count": new Element("span")};
const $ = (id) => elements[id];
const DATA = {settings_error: "invalid settings", live: [{request_id: "run-1", profile: "team-a",
  repository: "projects/app", status: "running", started_epoch: 1}]};
const SERVED = true;
function node(tag, cls, text) { const el = new Element(tag); el.textContent = text || ""; return el; }
function attemptPill(status) { return node("span", "", status); }
function reviewerLabel(run) { return run.profile; }
function fmtElapsed() { return "00:01"; }
function clientNow() { return 2; }
"""
        assertions = r"""
renderLive(new Map());
const actions = elements.live.children[0].children[1];
const stop = actions.children.find((child) => child.textContent === "Stop");
assert(stop, "the degraded live renderer still creates Stop");
assert.equal(stop.dataset.stop, "run-1");
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "function renderLive(attempts)" + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_degraded_setup_renderer_hides_settings_write_forms(self) -> None:
        code = dashboard._TEMPLATE.split("function renderSetup() {", 1)[1].split("function showSignIn()", 1)[0]
        harness = r"""
const assert = require("node:assert/strict");
const elements = Object.fromEntries(["review-policy",
  "setup-root-form", "setup-configured", "setup-sign-in", "setup-first-run", "setup-root-display",
  "setup-panel", "overview", "setup-auth-profile", "setup-profile-status", "setup-map-profile",
  "setup-map-form", "setup-auth-status", "setup-login-command", "setup-login-copy", "setup-auth-check"]
  .map((id) => [id, {hidden: false, disabled: false, value: "", textContent: "", dataset: {},
    nextElementSibling: null, before() {}}]));
elements["setup-panel"].nextElementSibling = elements.overview;
const $ = (id) => elements[id];
const DATA = {review_policy:"2 slots", settings_error: "invalid config",
  setup: {ready: false, root: "/repos", profiles: {}}, profiles: []};
let repoCheck = null, pendingProfileSelection = "";
const checkingSignIn = new Set(), signInResults = new Map();
function fillSetupProfiles() {}
function showSignIn() {}
function updateMappingControls() {}
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "function renderSetup() {" + code + "renderSetup();\n"
            'assert.equal($("review-policy").textContent, "2 slots");\n'
            'assert.equal($("setup-root-form").hidden, true);\n'
            'assert.equal($("setup-configured").hidden, true);\n'
            'assert.equal($("setup-first-run").hidden, true);\n',
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_first_run_hint_shows_only_until_a_profile_exists(self) -> None:
        code = dashboard._TEMPLATE.split("function renderSetup() {", 1)[1].split("function showSignIn()", 1)[0]
        harness = r"""
const assert = require("node:assert/strict");
const elements = Object.fromEntries(["review-policy",
  "setup-root-form", "setup-configured", "setup-sign-in", "setup-first-run", "setup-root-display",
  "setup-panel", "overview", "setup-auth-profile", "setup-profile-status", "setup-map-profile",
  "setup-map-form", "setup-auth-status", "setup-login-command", "setup-login-copy", "setup-auth-check"]
  .map((id) => [id, {hidden: false, disabled: false, value: "", textContent: "", dataset: {},
    nextElementSibling: null, before() {}}]));
elements["setup-panel"].nextElementSibling = elements.overview;
const $ = (id) => elements[id];
let DATA = {setup: {ready: false, root: "/repos", profiles: {}}, profiles: []};
let repoCheck = null, pendingProfileSelection = "";
function fillSetupProfiles() {}
function showSignIn() {}
function updateMappingControls() {}
"""
        assertions = r"""
renderSetup();
assert.equal($("setup-first-run").hidden, false);
DATA = {setup: {ready: true, root: "/repos", profiles: {"team-a": "login"}},
  profiles: [{name: "team-a", repos: []}]};
renderSetup();
assert.equal($("setup-first-run").hidden, true);
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "function renderSetup() {" + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_queue_positions_are_per_profile_and_exclude_running_reviews(self) -> None:
        now = time.time()
        for run_id, profile, status, age in (
            ("a-running", "team-a", "running", 50),
            ("a-second", "team-a", "waiting", 10),
            ("a-first", "team-a", "waiting", 30),
            ("b-first", "team-b", "waiting", 20),
        ):
            self.ws.state.mark_running(
                run_id, {"profile": profile, "status": status, "started_at_utc": utc_iso(now - age)}
            )
        status, raw = self.srv.request("GET", "/api/data")
        self.assertEqual(status, 200)
        live = json.loads(raw)["live"]
        self.assertEqual(
            [(row["request_id"], row.get("queue_position")) for row in live],
            [("a-running", None), ("a-first", 1), ("b-first", 1), ("a-second", 2)],
        )

    def test_requests_endpoint_does_not_inspect_legacy_reports(self) -> None:
        with mock.patch.object(self.ws.state, "report_file", side_effect=AssertionError("legacy report read")):
            status, body = self.srv.request("GET", "/api/requests")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"requests": []})

    def test_request_warning_stays_outside_the_saved_request_hidden_overview(self) -> None:
        html = dashboard._TEMPLATE
        warning = html.index('<p class="small" id="request-warning"')
        overview = html.index('<div class="overview" id="overview">')
        self.assertLess(warning, overview)
        hidden_request_view = html.split("body.request-page :is(", 1)[1].split("){display:none}", 1)[0]
        self.assertNotIn("#request-warning", hidden_request_view)
        self.assertIn(
            "body.request-page #request-warning:not([hidden]){position:sticky;top:0;z-index:6;"
            "max-height:min(30vh,12rem);overflow-y:auto}",
            html,
        )
        self.assertIn('<p class="small" id="request-warning" role="status" tabindex="0" hidden></p>', html)
        self.assertIn("body.request-page #request-warning:not([hidden]){top:56px}", html)
        self.assertIn("body.request-page:has(.rail.open) #request-warning:not([hidden]){position:static}", html)
        self.assertEqual(html.count("html:has(body.request-page #request-warning:not([hidden]))"), 2)
        self.assertNotIn("body.request-page:has(#request-warning:not([hidden])) :is(", html)

    def test_dashboard_skips_a_bad_request_and_keeps_valid_attempt_stop_data(self) -> None:
        repo = self.ws.root / "projects/app"
        shutil.rmtree(repo / ".git")
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.email", "alice@example.com")
        git(repo, "config", "user.name", "alice-example")
        (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "base")
        store = RequestStore(self.ws.state)
        valid = store.create(repo, "projects/app", base="HEAD", profiles=["team-a"])
        run = store.runs(valid["id"])[0]
        store.update_run(valid["id"], run["id"], status="running")
        self.ws.state.mark_running(
            run["id"],
            {
                "pid": os.getpid(),
                "request_id": run["id"],
                "profile": "team-a",
                "repository": "projects/app",
                "status": "running",
                "started_at_utc": utc_iso(),
            },
        )
        damaged = store.create(repo, "projects/damaged", base="HEAD")
        wrong_shape = store.create(repo, "projects/wrong-shape", base="HEAD")
        (store.records / damaged["id"] / "request.json").write_text('{"id":', encoding="utf-8")
        (store.records / wrong_shape["id"] / "request.json").write_text(
            json.dumps(["not", "an", "object"]), encoding="utf-8"
        )

        status, body = self.srv.request("GET", "/api/data")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual([request["id"] for request in data["requests"]], [valid["id"]])
        self.assertEqual(data["live"][0]["grouped_request_id"], valid["id"])
        self.assertEqual(len(data["request_warnings"]), 2)
        self.assertIn(damaged["id"], " ".join(data["request_warnings"]))
        self.assertIn(wrong_shape["id"], " ".join(data["request_warnings"]))

        status, body = self.srv.request("GET", "/api/requests")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual([request["id"] for request in payload["requests"]], [valid["id"]])
        self.assertEqual(len(payload["warnings"]), 2)
        self.assertIn(damaged["id"], " ".join(payload["warnings"]))
        self.assertIn(wrong_shape["id"], " ".join(payload["warnings"]))

        status, body = self.srv.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(damaged["id"].encode(), body)
        self.assertIn(wrong_shape["id"].encode(), body)
        self.assertIn(b"request-warning", body)

        grouped = mock.Mock()
        grouped.stop.return_value = {run["id"]: {"stop_requested": True}}
        action_server = Server(self, self.ws, command_prefix=["python3"], grouped=grouped)
        status, body = action_server.post(f"/api/requests/{valid['id']}/stop/{run['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)[run["id"]]["stop_requested"], True)
        grouped.stop.assert_called_once_with(valid["id"], run["id"])

        (store.records / damaged["id"] / "request.json").write_text(json.dumps(damaged), encoding="utf-8")
        (store.records / wrong_shape["id"] / "request.json").write_text(json.dumps(wrong_shape), encoding="utf-8")
        status, body = self.srv.request("GET", "/api/data")
        self.assertEqual(status, 200)
        self.assertNotIn("request_warnings", json.loads(body))


class GroupedEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.grouped = mock.Mock()
        self.grouped.store.runs.return_value = [{"id": "run-1", "status": "pending"}]
        self.grouped.store.read.side_effect = lambda request_id: {"id": request_id}
        self.srv = Server(self, self.ws, command_prefix=["fluffle"], grouped=self.grouped)
        self.payload = {"repo": "projects/app", "base": "main", "profiles": ["team-a", "team-b"]}

    def test_grouped_routes_keep_the_same_write_boundary(self) -> None:
        self.assertEqual(self.srv.post("/api/requests", self.payload, host="elsewhere.example")[0], 403)
        self.assertEqual(self.srv.request("POST", "/api/requests", body=b"{}")[0], 403)
        srv = Server(self, self.ws)
        self.assertEqual(srv.post("/api/requests", self.payload)[0], 503)
        self.assertEqual(srv.post("/api/requests/req-1/add", {"profile": "team-a"})[0], 503)
        srv = Server(self, self.ws, grouped=self.grouped)
        self.assertEqual(srv.post("/api/requests", self.payload)[0], 503)
        self.assertEqual(srv.post("/api/requests/req-1/add", {"profile": "team-a"})[0], 503)

    def test_requests_are_in_initial_data_and_refresh(self) -> None:
        request = {
            "id": "req-test",
            "repository": "projects/app",
            "base": "base-sha",
            "head": "head-sha",
            "docker_config_dir": "/private/config",
        }
        attempts = [
            {
                "id": "run-test",
                "status": "pending",
                "retry_of": "run-original",
                "worker_pid": 123,
                "docker_daemon_id": "daemon-secret",
                "docker_config_dir": "/private/config",
                "execution_claim": "claim-secret",
            }
        ]
        expected = {
            "id": "req-test",
            "repository": "projects/app",
            "base": "base-sha",
            "head": "head-sha",
            "runs": [
                {
                    "id": "run-test",
                    "provider": "coderabbit",
                    "status": "pending",
                    "retryable": False,
                    "retry_of": "run-original",
                }
            ],
        }
        with mock.patch.object(dashboard, "RequestStore") as factory:
            factory.return_value.list.return_value = [request]
            factory.return_value.runs.return_value = attempts
            for path in ("/api/data", "/api/requests"):
                status, result = self.srv.request("GET", path)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(result)["requests"], [expected])
            page = self.srv.request("GET", "/")[1]
            self.assertIn(b"run-test", page)
            self.assertIn(b"const GROUPED_ACTIONS = true;", page)
            self.assertIn(b"docker_confirmed", page)
            self.assertNotIn(b"claim-secret", page)
            self.assertNotIn(b"daemon-secret", page)
            srv = Server(self, self.ws)
            self.assertIn(b"const GROUPED_ACTIONS = false;", srv.request("GET", "/")[1])

    def test_display_requests_names_the_provider_of_records_from_before_it_was_saved(self) -> None:
        runs = [{"id": "old", "profile": "team-a", "status": "failure"}, {"id": "new", "provider": "pr-agent"}]
        shown = dashboard.display_requests([{"id": "req-1", "runs": runs}])[0]["runs"]
        self.assertEqual([run["provider"] for run in shown], ["coderabbit", "pr-agent"])

    def test_display_requests_blocks_retry_during_pending_cleanup_and_hides_runtime_fields(self) -> None:
        requests = [
            {
                "id": "req-pending",
                "docker_host": "tcp://private",
                "runs": [
                    {
                        "id": "run-pending",
                        "status": "failure",
                        "reason": "cleanup pending",
                        "execution_claim": "claim",
                        "docker_cleanup_confirmed": False,
                        "worker_pid": 123,
                    }
                ],
            },
            {"id": "req-clean", "base": "sha", "runs": [{"id": "run-clean", "status": "complete"}]},
        ]
        displayed = dashboard.display_requests(requests)
        self.assertFalse(displayed[0]["runs"][0]["retryable"])
        self.assertTrue(displayed[1]["runs"][0]["retryable"])
        self.assertNotIn("docker_host", displayed[0])
        self.assertNotIn("execution_claim", displayed[0]["runs"][0])
        self.assertNotIn("worker_pid", displayed[0]["runs"][0])

    def test_dashboard_server_shutdown_cancels_queued_recovery_checks(self) -> None:
        pool = mock.Mock()
        server = dashboard.DashboardHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler, recovery_pool=pool)
        server.server_close()
        pool.shutdown.assert_called_once_with(wait=False, cancel_futures=True)

    def test_failed_launch_settlement_retry_rechecks_attempt_ownership(self) -> None:
        runs = [
            {"id": "run-unowned", "status": "pending"},
            {"id": "run-claimed", "status": "pending", "launch_pid": os.getpid() + 1},
            {"id": "run-running", "status": "running", "worker_pid": os.getpid() + 1},
        ]
        store = mock.Mock()
        store.runs.return_value = runs
        queued = []
        recovery_timer = mock.Mock()
        owned_run_ids = {run["id"] for run in runs}

        def release_owned_reservations() -> None:
            with dashboard._RECOVERY_LOCK:
                dashboard._RECOVERING.difference_update(owned_run_ids)

        self.addCleanup(release_owned_reservations)

        def enqueue(work):
            queued.append(work)
            return mock.Mock()

        with (
            mock.patch.object(dashboard, "RequestStore", return_value=store),
            mock.patch.object(dashboard._RECOVERY_POOL, "submit", side_effect=enqueue),
            mock.patch.object(dashboard.threading, "Timer", return_value=recovery_timer),
            mock.patch.object(dashboard, "settle_abandoned") as settle,
        ):
            dashboard.retry_worker_failure_settlement(
                self.ws.state, "req-1", {run["id"] for run in runs}, "launch failed"
            )
            self.assertEqual(len(queued), 1)
            dashboard.retry_worker_failure_settlement(self.ws.state, "req-1", {"run-unowned"}, "launch failed")
            self.assertEqual(len(queued), 1, "an attempt already being settled is not queued twice")
            runs[0]["launch_pid"] = os.getpid() + 1
            queued[0]()
            settle.assert_not_called()
        recovery_timer.start.assert_called_once_with()
        with dashboard._RECOVERY_LOCK:
            self.assertFalse(set(run["id"] for run in runs) & dashboard._RECOVERING)

    def test_failed_launch_settlement_retries_after_a_poll_releases_its_reservation(self) -> None:
        queued = []
        timers = []

        class FakeTimer:
            def __init__(self, delay, function, args=()):
                self.delay, self.function, self.args = delay, function, args
                self.daemon = False
                timers.append(self)

            def start(self):
                pass

            def fire(self):
                self.function(*self.args)

        class FakeFuture:
            def add_done_callback(self, _callback):
                pass

        store = mock.Mock()
        with dashboard._RECOVERY_LOCK:
            dashboard._RECOVERING.add("run-poll-owned")
        try:
            with (
                mock.patch.object(
                    dashboard._RECOVERY_POOL,
                    "submit",
                    side_effect=lambda work: (queued.append(work), FakeFuture())[1],
                ),
                mock.patch.object(dashboard.threading, "Timer", side_effect=FakeTimer),
                mock.patch.object(dashboard, "RequestStore", return_value=store),
                mock.patch.object(dashboard, "settle_worker_failure") as settle,
            ):
                dashboard.retry_worker_failure_settlement(
                    self.ws.state, "req-poll-owned", {"run-poll-owned"}, "launch failed"
                )
                self.assertEqual(queued, [], "launch recovery waits while a poll owns the reservation")
                self.assertEqual(len(timers), 1)
                self.assertEqual(timers[0].delay, 0.25)
                with dashboard._RECOVERY_LOCK:
                    dashboard._RECOVERING.remove("run-poll-owned")
                timers[0].fire()
                self.assertEqual(len(queued), 1, "launch recovery is queued after the poll releases its reservation")
                queued[0]()
                settle.assert_called_once_with(
                    self.ws.state, store, "req-poll-owned", {"run-poll-owned"}, "launch failed", context=None
                )
        finally:
            with dashboard._RECOVERY_LOCK:
                dashboard._RECOVERING.discard("run-poll-owned")

    def test_failed_launch_settlement_retry_reports_errors_without_leaking_reservation(self) -> None:
        def discard_retry_reservation() -> None:
            with dashboard._RECOVERY_LOCK:
                dashboard._RECOVERING.discard("run-retry")

        self.addCleanup(discard_retry_reservation)
        queued = []
        timers = []

        class FakeTimer:
            def __init__(self, delay, function, args=()):
                self.delay = delay
                self.function = function
                self.args = args
                self.daemon = False
                timers.append(self)

            def start(self):
                pass

            def fire(self):
                self.function(*self.args)

        class FakeFuture:
            def add_done_callback(self, _callback):
                pass

        def submit(function, *args):
            queued.append((function, args))
            return FakeFuture()

        with (
            mock.patch.object(dashboard._RECOVERY_POOL, "submit", side_effect=submit),
            mock.patch.object(
                dashboard, "settle_worker_failure", side_effect=[RuntimeError("store unavailable"), None]
            ),
            mock.patch.object(dashboard.threading, "Timer", side_effect=FakeTimer),
            mock.patch("builtins.print") as print_error,
        ):
            with dashboard._RECOVERY_LOCK:
                dashboard._RECOVERING.discard("run-retry")
            dashboard.retry_worker_failure_settlement(self.ws.state, "req-retry", {"run-retry"}, "launch failed")
            work, args = queued.pop(0)
            work(*args)
            with dashboard._RECOVERY_LOCK:
                self.assertIn("run-retry", dashboard._RECOVERING)
            self.assertEqual(timers[0].delay, 0.25)
            timers[0].fire()
            self.assertEqual(len(queued), 1, "the timer submits exactly one retry")
            work, args = queued.pop()
            work(*args)
        print_error.assert_called_once()
        self.assertIn("store unavailable", print_error.call_args.args[0])
        with dashboard._RECOVERY_LOCK:
            self.assertNotIn("run-retry", dashboard._RECOVERING)

        timers.clear()
        queued.clear()
        with (
            mock.patch.object(dashboard._RECOVERY_POOL, "submit", side_effect=submit),
            mock.patch.object(
                dashboard, "settle_worker_failure", side_effect=[RuntimeError("store unavailable"), None]
            ) as settle,
            mock.patch.object(dashboard.threading, "Timer", side_effect=FakeTimer),
            mock.patch("builtins.print", side_effect=OSError("stderr closed")),
        ):
            dashboard.retry_worker_failure_settlement(self.ws.state, "req-retry", {"run-retry"}, "launch failed")
            work, args = queued.pop(0)
            work(*args)
            self.assertEqual(len(timers), 1)
            self.assertEqual(timers[0].delay, 0.25)
            timers[0].fire()
            self.assertEqual(len(queued), 1, "the timer submits exactly one retry")
            work, args = queued.pop()
            work(*args)
        self.assertEqual(settle.call_count, 2)
        with dashboard._RECOVERY_LOCK:
            self.assertNotIn("run-retry", dashboard._RECOVERING)

    def test_failed_launch_settlement_retry_releases_reservation_if_pool_is_shutting_down(self) -> None:
        recovery_pool = mock.Mock()
        recovery_pool.submit.side_effect = RuntimeError("shutdown")
        with mock.patch.object(dashboard._RECOVERY_POOL, "submit", side_effect=AssertionError("global pool used")):
            dashboard.retry_worker_failure_settlement(
                self.ws.state, "req-1", {"run-shutdown"}, "launch failed", recovery_pool=recovery_pool
            )
        recovery_pool.submit.assert_called_once()
        with dashboard._RECOVERY_LOCK:
            self.assertNotIn("run-shutdown", dashboard._RECOVERING)

    def test_delayed_failed_launch_retry_releases_reservation_if_pool_shuts_down(self) -> None:
        def discard_own_reservation() -> None:
            with dashboard._RECOVERY_LOCK:
                dashboard._RECOVERING.discard("run-retry")

        self.addCleanup(discard_own_reservation)
        queued = []
        timers = []
        shutting_down = False
        recovery_pool = mock.Mock()

        class FakeFuture:
            def add_done_callback(self, _callback):
                pass

        def submit(function, *args):
            if shutting_down:
                raise RuntimeError("shutdown")
            queued.append(function)
            return FakeFuture()

        class FakeTimer:
            def __init__(self, _delay, function, args=()):
                self.function, self.args = function, args
                timers.append(self)

            def start(self):
                pass

            def fire(self):
                self.function(*self.args)

        recovery_pool.submit.side_effect = submit
        with (
            mock.patch.object(dashboard._RECOVERY_POOL, "submit", side_effect=AssertionError("global pool used")),
            mock.patch.object(dashboard, "settle_worker_failure", side_effect=RuntimeError("store unavailable")),
            mock.patch.object(dashboard.threading, "Timer", side_effect=FakeTimer),
            mock.patch("builtins.print"),
        ):
            with dashboard._RECOVERY_LOCK:
                dashboard._RECOVERING.discard("run-retry")
            dashboard.retry_worker_failure_settlement(
                self.ws.state, "req-retry", {"run-retry"}, "launch failed", recovery_pool=recovery_pool
            )
            queued[0]()
            self.assertIn("run-retry", dashboard._RECOVERING)
            shutting_down = True
            timers[0].fire()
            self.assertNotIn("run-retry", dashboard._RECOVERING)

    def test_cancelled_failed_launch_retry_releases_its_reservation(self) -> None:
        def discard_reservations() -> None:
            with dashboard._RECOVERY_LOCK:
                dashboard._RECOVERING.discard("run-cancelled")
                dashboard._RECOVERING.discard("run-active")

        self.addCleanup(discard_reservations)
        with dashboard._RECOVERY_LOCK:
            dashboard._RECOVERING.add("run-cancelled")
        dashboard._forget_cancelled_reservation(mock.Mock(cancelled=mock.Mock(return_value=True)), {"run-cancelled"})
        with dashboard._RECOVERY_LOCK:
            self.assertNotIn("run-cancelled", dashboard._RECOVERING)
            dashboard._RECOVERING.add("run-active")
        dashboard._forget_cancelled_reservation(mock.Mock(cancelled=mock.Mock(return_value=False)), {"run-active"})
        with dashboard._RECOVERY_LOCK:
            self.assertIn("run-active", dashboard._RECOVERING)
            dashboard._RECOVERING.discard("run-active")

    def test_cancelled_initial_failed_launch_retry_releases_its_reservation(self) -> None:
        def discard_reservation() -> None:
            with dashboard._RECOVERY_LOCK:
                dashboard._RECOVERING.discard("run-cancelled-initial")

        self.addCleanup(discard_reservation)
        future = mock.Mock()
        callbacks = []
        future.add_done_callback.side_effect = callbacks.append
        recovery_pool = mock.Mock()
        recovery_pool.submit.return_value = future
        with dashboard._RECOVERY_LOCK:
            dashboard._RECOVERING.discard("run-cancelled-initial")
        with mock.patch.object(dashboard._RECOVERY_POOL, "submit", side_effect=AssertionError("global pool used")):
            dashboard.retry_worker_failure_settlement(
                self.ws.state,
                "req-cancelled-initial",
                {"run-cancelled-initial"},
                "launch failed",
                recovery_pool=recovery_pool,
            )
        with dashboard._RECOVERY_LOCK:
            self.assertIn("run-cancelled-initial", dashboard._RECOVERING)
            self.assertEqual(len(callbacks), 1)
        callbacks[0](mock.Mock(cancelled=mock.Mock(return_value=True)))
        with dashboard._RECOVERY_LOCK:
            self.assertNotIn("run-cancelled-initial", dashboard._RECOVERING)

    def test_snapshot_does_not_schedule_recovery_or_release_saved_targets(self) -> None:
        request = {"id": "req-snapshot", "runs": []}
        run = {
            "id": "run-snapshot",
            "status": "failure",
            "docker_cleanup_confirmed": True,
            "docker_context": "pinned-context",
            "docker_config_dir": "/private/docker/config",
        }
        with (
            mock.patch.object(dashboard, "request_metadata", return_value=[{**request, "runs": [run]}]) as metadata,
            mock.patch.object(docker, "release_target") as release,
        ):
            dashboard.write_snapshot(
                self.ws.config(), self.ws.state, __import__("datetime").UTC, self.ws.base / "snapshot.html"
            )
        self.assertFalse(metadata.call_args.kwargs["background"])
        self.assertFalse(metadata.call_args.kwargs["recover"])
        release.assert_not_called()

    def test_metadata_can_read_requests_without_recovery_side_effects(self) -> None:
        request = {"id": "req-read-only"}
        run = {
            "id": "run-read-only",
            "status": "failure",
            "execution_claim": "claimed",
            "docker_cleanup_confirmed": False,
        }
        store = mock.Mock()
        store.list.return_value = [request]
        store.runs.return_value = [run]
        with (
            mock.patch.object(dashboard, "RequestStore", return_value=store),
            mock.patch.object(dashboard, "settle_abandoned") as settle,
            mock.patch.object(docker, "release_target") as release,
        ):
            data = dashboard.request_metadata(self.ws.state, recover=False)
        settle.assert_not_called()
        release.assert_not_called()
        self.assertFalse(data[0]["runs"][0]["docker_cleanup_confirmed"])

    def test_snapshot_reads_legacy_metadata_and_leaves_dead_running_marker_in_place(self) -> None:
        state = self.ws.state
        request = "req-legacy"
        run = "run-legacy"
        legacy = state.data_dir / "requests"
        saved = legacy / "records" / request
        saved.mkdir(parents=True)
        (saved / "request.json").write_text(
            json.dumps(
                {
                    "id": request,
                    "repository": "projects/app",
                    "provider_origin": "",
                    "base": "base",
                    "head": "head",
                    "local": False,
                    "include_untracked": False,
                    "patch_sha256": None,
                    "created_at_utc": utc_iso(),
                }
            ),
            encoding="utf-8",
        )
        (legacy / "runs").mkdir()
        (legacy / "runs" / f"{request}.json").write_text(
            json.dumps([{"id": run, "status": "running", "worker_pid": 42}]), encoding="utf-8"
        )
        state.mark_running(run, {"pid": 42, "started_at_utc": utc_iso(), "status": "running"})
        snapshot = self.ws.base / "snapshot.html"
        with mock.patch("fluffle.state.pid_alive", return_value=False):
            dashboard.write_snapshot(self.ws.config(), state, __import__("datetime").UTC, snapshot)
        self.assertIn(request, snapshot.read_text(encoding="utf-8"))
        self.assertIn(run, snapshot.read_text(encoding="utf-8"))
        self.assertTrue((saved / "request.json").is_file())
        self.assertTrue((state.running_dir() / f"{run}.json").is_file())
        self.assertFalse((state.data_dir / ".fluffle-requests").is_dir())

        legacy.rename(state.data_dir / ".fluffle-requests")
        with mock.patch("fluffle.state.pid_alive", return_value=False):
            dashboard.write_snapshot(self.ws.config(), state, __import__("datetime").UTC, snapshot)
        self.assertIn(request, snapshot.read_text(encoding="utf-8"))
        self.assertIn(run, snapshot.read_text(encoding="utf-8"))

    def test_serve_shuts_down_recovery_pool_if_initial_recovery_fails(self) -> None:
        pool = mock.Mock()
        with (
            mock.patch.object(dashboard, "ThreadPoolExecutor", return_value=pool),
            mock.patch.object(dashboard, "request_metadata", side_effect=RuntimeError("recovery failed")),
            self.assertRaisesRegex(RuntimeError, "recovery failed"),
        ):
            dashboard.serve(self.ws.config(), self.ws.state, __import__("datetime").UTC, 0, grouped=object())
        pool.shutdown.assert_called_once_with(wait=False, cancel_futures=True)

    def test_serve_rethrows_server_setup_failure_without_a_recovery_pool(self) -> None:
        with (
            mock.patch.object(dashboard, "DashboardHTTPServer", side_effect=OSError("bind failed")),
            self.assertRaisesRegex(OSError, "bind failed"),
        ):
            dashboard.serve(self.ws.config(), self.ws.state, __import__("datetime").UTC, 0)

    def test_cancelled_recovery_future_releases_its_reservation(self) -> None:
        future = mock.Mock()
        future.cancelled.return_value = True
        with dashboard._RECOVERY_LOCK:
            dashboard._RECOVERING.add("run-cancelled")
        dashboard._forget_cancelled_recovery(future, "run-cancelled")
        with dashboard._RECOVERY_LOCK:
            self.assertNotIn("run-cancelled", dashboard._RECOVERING)

    def test_get_settles_dead_worker_only_after_container_cleanup(self) -> None:
        request = {"id": "req-1"}
        run = {"id": "run-1", "status": "running", "worker_pid": 123}
        store = mock.Mock()
        store.list.return_value = [request]
        store.runs.return_value = [run]
        log = self.ws.state.running_log("run-1")
        log.parent.mkdir(exist_ok=True)
        log.write_text("original log", encoding="utf-8")

        def cleanup_before_terminal_update(*args):
            self.assertFalse(store.update_run.called)
            return True

        with (
            mock.patch.object(dashboard, "RequestStore", return_value=store),
            mock.patch.object(grouped_review, "pid_alive", return_value=False),
            mock.patch.object(docker, "remove_review_container", side_effect=cleanup_before_terminal_update) as cleanup,
        ):
            store.update_run.return_value = {
                **run,
                "status": "failure",
                "reason": "Review worker exited. Retry the attempt.",
            }
            result = dashboard.request_metadata(self.ws.state)
            finished = {**run, "status": "complete", "docker_cleanup_confirmed": True}
            store.runs.return_value = [finished]
            self.assertEqual(dashboard.request_metadata(self.ws.state)[0]["runs"], [{**finished, "has_log": True}])
            store.runs.return_value = [run]
        self.assertEqual(
            result[0]["runs"][0],
            {
                **run,
                "status": "failure",
                "reason": "Review worker exited. Retry the attempt.",
                "has_log": True,
            },
        )
        cleanup.assert_called_once_with(None, "fluffle-run-1")
        store.update_run.assert_called_once_with(
            "req-1",
            "run-1",
            status="failure",
            reason="Review worker exited. Retry the attempt.",
            docker_cleanup_confirmed=True,
            docker_create_inflight=False,
            docker_create_uncertain=False,
            docker_create_pid=None,
            docker_create_started=None,
        )

    def test_dead_worker_preserves_exact_legacy_history_outcome_and_report(self) -> None:
        run = {"id": "run-exact", "status": "running", "worker_pid": 123}
        self.ws.state.append_run(
            {
                "request_id": "run-exact",
                "profile": "team-a",
                "repository": "projects/app",
                "result": "success",
                "output_path": "data/team-a/run-exact.txt",
            }
        )
        self.ws.state.append_run(
            {
                "request_id": "run-other",
                "result": "failure",
                "output_path": "data/team-a/run-other.txt",
            }
        )
        history = grouped_review.recovery_history(self.ws.state)
        self.assertEqual(
            grouped_review.recovered_run(self.ws.state, history, run),
            ("failure", "Review runner did not provide valid completion evidence."),
        )
        self.ws.state.write_evidence("run-exact", {"completion_status": "review_completed"})
        self.assertEqual(grouped_review.recovered_run(self.ws.state, history, run), ("complete", "success"))
        store = mock.Mock()
        store.runs.return_value = [run]
        with mock.patch.object(docker, "remove_review_container", return_value=True):
            dashboard.settle_worker_failure(self.ws.state, store, "req-1", {"run-exact"}, "worker exited", 123)
        store.update_run.assert_called_once_with(
            "req-1",
            "run-exact",
            status="complete",
            reason="success",
            docker_cleanup_confirmed=True,
            docker_create_inflight=False,
            docker_create_uncertain=False,
            docker_create_pid=None,
            docker_create_started=None,
        )

    def test_dead_worker_maps_legacy_non_success_and_unknown_results(self) -> None:
        run = {"id": "run-exact", "status": "running", "worker_pid": 123}
        for result, expected in (("failure", "failure"), ("incomplete", "failure"), ("blocked", "failure")):
            with self.subTest(result=result):
                self.ws.state.append_run({"request_id": "run-exact", "result": result})
                self.assertEqual(
                    grouped_review.recovered_run(self.ws.state, grouped_review.recovery_history(self.ws.state), run)[0],
                    expected,
                )
                self.ws.state.runs_csv.unlink()
        self.ws.state.append_run({"request_id": "run-exact", "result": "new-result"})
        self.assertEqual(
            grouped_review.recovered_run(self.ws.state, grouped_review.recovery_history(self.ws.state), run)[0],
            "failure",
        )

    def test_dead_worker_requires_completion_evidence_like_the_live_path(self) -> None:
        cases = (
            ("skipped", "review_skipped", "skipped"),
            ("skipped", "review_completed", "failure"),
            ("reused", "review_skipped", "complete"),
            ("skipped", None, "failure"),
        )
        for result, completion, expected in cases:
            with self.subTest(result=result, completion=completion):
                if completion is None:
                    (self.ws.state.data_dir / "evidence" / "run-1.json").unlink(missing_ok=True)
                else:
                    self.ws.state.write_evidence("run-1", {"completion_status": completion})
                history = {"run-1": {"request_id": "run-1", "result": result}}
                self.assertEqual(grouped_review.recovered_run(self.ws.state, history, {"id": "run-1"})[0], expected)

    def test_dead_worker_preserves_a_recorded_quota_refusal(self) -> None:
        self.ws.state.append_run({"request_id": "run-1", "result": "failure", "exit_code": "75"})
        attempt = {"id": "run-1", "status": "running"}
        self.assertEqual(
            grouped_review.recovered_run(self.ws.state, grouped_review.recovery_history(self.ws.state), attempt)[0],
            "refused",
        )

    def test_dead_worker_preserves_interruption_over_raw_quota_exit(self) -> None:
        self.ws.state.append_run({"request_id": "run-1", "result": "interrupted", "exit_code": "75"})
        attempt = {"id": "run-1", "status": "running"}
        self.assertEqual(
            grouped_review.recovered_run(self.ws.state, grouped_review.recovery_history(self.ws.state), attempt)[0],
            "stopped",
        )

    def test_start_validates_the_scope_and_passes_wait(self) -> None:
        for override in (
            {"repo": 2},
            {"repo": " "},
            {"base": 2},
            {"base": " "},
            {"base": "HEAD\0"},
            {"repo": "projects/app\0"},
            {"profiles": "team-a"},
            {"profiles": []},
            {"profiles": [1]},
            {"local": "yes"},
            {"include_untracked": "no"},
            {"wait": "false"},
        ):
            with self.subTest(override=override):
                self.assertEqual(self.srv.post("/api/requests", {**self.payload, **override})[0], 400)
        self.grouped.create.side_effect = ConfigError("bad scope")
        self.assertEqual(self.srv.post("/api/requests", self.payload)[0], 400)

        self.grouped.create.side_effect = None
        request, attempts = {"id": "req-1"}, [{"id": "run-1", "status": "pending"}]
        shown = {"id": "run-1", "provider": "coderabbit", "status": "pending", "retryable": False}
        self.grouped.create.return_value = request, attempts
        with mock.patch.object(dashboard, "spawn", side_effect=OSError("launch failed")):
            self.assertEqual(self.srv.post("/api/requests", self.payload)[0], 500)
        self.grouped.store.update_run.reset_mock()
        with mock.patch.object(dashboard, "spawn") as launch:
            status, result = self.srv.post(
                "/api/requests", {**self.payload, "wait": True, "expected_root": str(self.ws.root)}
            )
            self.assertEqual(status, 202)
            self.assertEqual(
                json.loads(result),
                {"request": request, "runs": [shown]},
            )
            launch.assert_called_once()
            self.assertEqual(
                launch.call_args.args,
                (
                    ["fluffle", "request", "_execute", "req-1", "run-1", "--await-launch", "--wait"],
                    self.ws.state.root / "launches",
                ),
            )
            log = self.ws.base / "worker.log"
            log.write_text("worker startup failed\n", encoding="utf-8")
            launch.call_args.kwargs["on_start"](10)
            self.grouped.store.transfer_launch.assert_called_once_with("req-1", {"run-1"}, 10)
            callback = launch.call_args.kwargs["on_exit"]
            callback(0, log, 10)
            self.grouped.store.update_run.assert_not_called()
            callback(1, log, 10)
            self.grouped.store.update_run.assert_called_once_with(
                "req-1",
                "run-1",
                status="failure",
                reason="worker startup failed",
                docker_cleanup_confirmed=True,
                docker_create_inflight=False,
                docker_create_uncertain=False,
                docker_create_pid=None,
                docker_create_started=None,
            )
            self.grouped.store.update_run.reset_mock()
        with mock.patch.object(dashboard, "spawn", side_effect=OSError):
            status, body = self.srv.post("/api/requests", self.payload)
        self.assertEqual(status, 500)
        self.assertEqual(
            json.loads(body),
            {
                "error": "Could not launch the review worker. Retry the attempt.",
                "request_id": "req-1",
                "saved": True,
            },
        )
        self.grouped.store.update_run.assert_called_once_with(
            "req-1",
            "run-1",
            status="failure",
            reason="Could not launch the review worker. Retry the attempt.",
            docker_cleanup_confirmed=True,
            docker_create_inflight=False,
            docker_create_uncertain=False,
            docker_create_pid=None,
            docker_create_started=None,
        )

    def test_group_start_requires_base_only_for_committed_changes(self) -> None:
        payload = {key: value for key, value in self.payload.items() if key != "base"}
        status, result = self.srv.post("/api/requests", payload)
        self.assertEqual(status, 400)
        self.assertIn("Base revision is required", json.loads(result)["error"])
        self.grouped.create.assert_not_called()
        request = {"id": "req-1", "local": True, "base": "head-sha", "head": "head-sha"}
        self.grouped.create.return_value = request, [{"id": "run-1", "status": "pending"}]
        with mock.patch.object(dashboard, "spawn"):
            for extra in ({}, {"base": "unavailable-ref"}):
                with self.subTest(extra=extra):
                    status, result = self.srv.post("/api/requests", {**payload, "local": True, **extra})
                    self.assertEqual(status, 202)
                    self.assertEqual(json.loads(result)["request"], request)
                    self.assertIsNone(self.grouped.create.call_args.kwargs["base"])
                    self.assertTrue(self.grouped.create.call_args.kwargs["local"])

    def test_group_start_rejects_a_relative_path_when_its_root_changed(self) -> None:
        changed_root = self.ws.base / "moved-code"
        changed_root.mkdir()
        self.ws.write_settings(f"root {changed_root}\nstate {self.ws.state_dir}\nprofile team-a 2\nprofile team-b 2\n")
        with mock.patch.object(dashboard, "spawn") as spawn:
            status, body = self.srv.post("/api/requests", {**self.payload, "expected_root": str(self.ws.root)})
        self.assertEqual(status, 400)
        self.assertIn("root changed", json.loads(body)["error"])
        self.grouped.create.assert_not_called()
        spawn.assert_not_called()

    def test_group_start_requires_a_text_expected_root(self) -> None:
        status, body = self.srv.post("/api/requests", {**self.payload, "expected_root": ["path"]})
        self.assertEqual(status, 400)
        self.assertIn("root", json.loads(body)["error"])

    def test_group_start_returns_saved_request_when_worker_failure_recovery_fails(self) -> None:
        self.grouped.create.return_value = ({"id": "req-saved"}, [{"id": "run-saved", "status": "pending"}])
        queued = []

        def enqueue(work):
            queued.append(work)
            return mock.Mock()

        with (
            mock.patch.object(dashboard, "spawn", side_effect=OSError("launch failed")),
            mock.patch.object(
                dashboard, "settle_worker_failure", side_effect=[OSError("state unavailable"), None]
            ) as settle_worker,
            mock.patch.object(dashboard.LOGGER, "error") as log_error,
            mock.patch.object(dashboard, "RequestStore", return_value=self.grouped.store),
            mock.patch.object(self.srv.server.recovery_pool, "submit", side_effect=enqueue),
        ):
            status, body = self.srv.post("/api/requests", self.payload)
            self.assertEqual(len(queued), 1, "failed synchronous settlement queues one ownership-checked retry")
            queued[0]()
        self.assertEqual(status, 500)
        self.assertEqual(
            json.loads(body),
            {
                "error": "The request was saved, but worker recovery could not be confirmed.",
                "request_id": "req-saved",
                "saved": True,
            },
        )
        log_error.assert_called_once()
        retry_call = settle_worker.call_args
        self.assertEqual(
            retry_call.args[2:5], ("req-saved", {"run-saved"}, "Could not launch the review worker. Retry the attempt.")
        )
        with dashboard._RECOVERY_LOCK:
            self.assertNotIn("run-saved", dashboard._RECOVERING)

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot end with spaces")
    def test_group_start_preserves_the_exact_repository_path(self) -> None:
        self.ws.add_repo("projects/app ")
        self.grouped.create.return_value = ({"id": "req-2"}, [{"id": "run-2", "status": "pending"}])
        with mock.patch.object(dashboard, "spawn"):
            status, _ = self.srv.post(
                "/api/requests", {**self.payload, "repo": "projects/app ", "expected_repository": "projects/app "}
            )
        self.assertEqual(status, 202)
        self.grouped.create.assert_called_once_with(
            "projects/app ",
            ["team-a", "team-b"],
            base="main",
            local=False,
            include_untracked=False,
            config=self.grouped.config,
            expected_repository="projects/app ",
        )

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot end with spaces")
    def test_group_start_falls_back_to_unpadded_input_if_exact_path_is_absent(self) -> None:
        self.grouped.create.return_value = ({"id": "req-3"}, [{"id": "run-3", "status": "pending"}])
        with mock.patch.object(dashboard, "spawn"):
            status, _ = self.srv.post("/api/requests", {**self.payload, "repo": "projects/app "})
        self.assertEqual(status, 202)
        self.grouped.create.assert_called_once_with(
            "projects/app",
            ["team-a", "team-b"],
            base="main",
            local=False,
            include_untracked=False,
            config=self.grouped.config,
        )

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot end with spaces")
    def test_group_start_falls_back_when_the_exact_name_is_not_a_checkout(self) -> None:
        (self.ws.root / "projects/app ").write_text("a file with a padded name", encoding="utf-8")
        self.grouped.create.return_value = ({"id": "req-file"}, [{"id": "run-file", "status": "pending"}])
        with mock.patch.object(dashboard, "spawn"):
            status, _ = self.srv.post("/api/requests", {**self.payload, "repo": "projects/app "})
        self.assertEqual(status, 202)
        self.grouped.create.assert_called_once_with(
            "projects/app",
            ["team-a", "team-b"],
            base="main",
            local=False,
            include_untracked=False,
            config=self.grouped.config,
        )

    def test_group_start_keeps_padded_input_when_neither_path_exists(self) -> None:
        self.grouped.create.return_value = ({"id": "req-4"}, [{"id": "run-4", "status": "pending"}])
        with mock.patch.object(dashboard, "spawn"):
            status, _ = self.srv.post("/api/requests", {**self.payload, "repo": "projects/missing "})
        self.assertEqual(status, 202)
        self.grouped.create.assert_called_once_with(
            "projects/missing ",
            ["team-a", "team-b"],
            base="main",
            local=False,
            include_untracked=False,
            config=self.grouped.config,
        )

    def test_group_start_returns_json_when_home_directory_cannot_be_resolved(self) -> None:
        with mock.patch.object(dashboard, "_request_repo_path", side_effect=RuntimeError("home unavailable")):
            status, body = self.srv.post("/api/requests", {**self.payload, "repo": "~/projects/app"})
        self.assertEqual(status, 400)
        self.assertIn("home directory", json.loads(body)["error"])

    def test_group_start_tries_trimmed_path_when_padded_path_cannot_expand(self) -> None:
        original_repo_path = dashboard._request_repo_path

        def repo_path(value):
            if value == "~ ":
                raise RuntimeError("unknown user")
            if value == "~":
                return Path("projects/app")
            return original_repo_path(value)

        self.grouped.create.return_value = ({"id": "req-trim"}, [{"id": "run-trim", "status": "pending"}])
        with mock.patch.object(dashboard, "_request_repo_path", repo_path), mock.patch.object(dashboard, "spawn"):
            status, _ = self.srv.post("/api/requests", {**self.payload, "repo": "~ "})
        self.assertEqual(status, 202)
        self.grouped.create.assert_called_once_with(
            "~", ["team-a", "team-b"], base="main", local=False, include_untracked=False, config=self.grouped.config
        )

    def test_group_start_keeps_home_error_if_both_padded_paths_fail_to_expand(self) -> None:
        with mock.patch.object(dashboard, "_request_repo_path", side_effect=RuntimeError("unknown user")):
            status, body = self.srv.post("/api/requests", {**self.payload, "repo": "~unknown "})
        self.assertEqual(status, 400)
        self.assertIn("home directory", json.loads(body)["error"])

    def test_group_start_keeps_exact_input_if_only_the_trimmed_path_cannot_expand(self) -> None:
        self.grouped.create.return_value = ({"id": "req-padded"}, [{"id": "run-padded", "status": "pending"}])
        with (
            mock.patch.object(
                dashboard,
                "_request_repo_path",
                side_effect=[Path("projects/missing "), RuntimeError("unknown user")],
            ),
            mock.patch.object(dashboard, "spawn"),
        ):
            status, _ = self.srv.post("/api/requests", {**self.payload, "repo": "projects/missing "})
        self.assertEqual(status, 202)
        self.grouped.create.assert_called_once_with(
            "projects/missing ",
            ["team-a", "team-b"],
            base="main",
            local=False,
            include_untracked=False,
            config=self.grouped.config,
        )

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot end with spaces")
    def test_group_start_does_not_trim_a_missing_generated_checkout(self) -> None:
        self.ws.add_repo("projects/app ")
        shutil.rmtree(self.ws.root / "projects" / "app ")
        status, body = self.srv.post(
            "/api/requests",
            {
                **self.payload,
                "repo": "projects/app ",
                "exact_repo": True,
                "expected_checkout": str((self.ws.root / "projects" / "app ").resolve()),
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("selected checkout changed or no longer exists", json.loads(body)["error"])
        self.grouped.create.assert_not_called()

    def test_group_start_requires_boolean_exact_checkout_flag(self) -> None:
        status, _ = self.srv.post("/api/requests", {**self.payload, "exact_repo": "yes"})
        self.assertEqual(status, 400)

    def test_group_start_requires_string_expected_repository_key(self) -> None:
        status, body = self.srv.post("/api/requests", {**self.payload, "expected_repository": ["projects/app"]})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body), {"error": "Check the saved repository key again before starting."})

    def test_group_start_requires_expected_path_for_exact_checkout(self) -> None:
        status, body = self.srv.post("/api/requests", {**self.payload, "exact_repo": True})
        self.assertEqual(status, 400)
        self.assertIn("Check the repository path again", json.loads(body)["error"])

    def test_group_start_accepts_exact_configured_root_checkout(self) -> None:
        (self.ws.root / ".git").mkdir()
        self.grouped.create.return_value = ({"id": "req-root"}, [{"id": "run-root", "status": "pending"}])
        root = str(self.ws.root.resolve())
        with mock.patch.object(dashboard, "spawn"):
            status, _ = self.srv.post(
                "/api/requests",
                {**self.payload, "repo": root, "exact_repo": True, "expected_checkout": root},
            )
        self.assertEqual(status, 202)
        self.grouped.create.assert_called_once_with(
            root,
            ["team-a", "team-b"],
            base="main",
            local=False,
            include_untracked=False,
            config=self.grouped.config,
            expected_repository=".",
            expected_checkout=root,
        )
        self.grouped.create.reset_mock()
        with mock.patch.object(dashboard, "spawn"):
            status, body = self.srv.post(
                "/api/requests",
                {
                    **self.payload,
                    "repo": root,
                    "exact_repo": True,
                    "expected_repository": ".",
                    "expected_checkout": root,
                },
            )
        self.assertEqual(status, 202, body)
        self.grouped.create.assert_called_once_with(
            root,
            ["team-a", "team-b"],
            base="main",
            local=False,
            include_untracked=False,
            config=self.grouped.config,
            expected_repository=".",
            expected_checkout=root,
        )

    def test_group_start_derives_checked_key_for_relative_exact_checkout(self) -> None:
        self.grouped.create.return_value = ({"id": "req-exact"}, [{"id": "run-exact", "status": "pending"}])
        checkout = self.ws.root / "projects/app"
        with mock.patch.object(dashboard, "spawn"):
            status, body = self.srv.post(
                "/api/requests",
                {
                    **self.payload,
                    "repo": "./projects/app",
                    "exact_repo": True,
                    "expected_checkout": str(checkout.resolve()),
                },
            )
        self.assertEqual(status, 202, body)
        self.grouped.create.assert_called_once_with(
            "./projects/app",
            ["team-a", "team-b"],
            base="main",
            local=False,
            include_untracked=False,
            config=self.grouped.config,
            expected_repository="projects/app",
            expected_checkout=str(checkout.resolve()),
        )

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_group_start_falls_back_from_outside_root_symlink_to_valid_checkout(self) -> None:
        self.ws.add_repo("projects/app ")
        padded = self.ws.root / "projects" / "app "
        shutil.rmtree(padded)
        outside = self.ws.base / "outside-checkout"
        (outside / ".git").mkdir(parents=True)
        padded.symlink_to(outside, target_is_directory=True)
        self.grouped.create.return_value = ({"id": "req-contained"}, [{"id": "run-contained", "status": "pending"}])
        with mock.patch.object(dashboard, "spawn"):
            status, _ = self.srv.post("/api/requests", {**self.payload, "repo": "projects/app "})
        self.assertEqual(status, 202)
        self.grouped.create.assert_called_once_with(
            "projects/app",
            ["team-a", "team-b"],
            base="main",
            local=False,
            include_untracked=False,
            config=self.grouped.config,
        )
        self.grouped.create.reset_mock()
        status, _ = self.srv.post(
            "/api/requests",
            {
                **self.payload,
                "repo": "projects/app ",
                "exact_repo": True,
                "expected_checkout": str(outside),
            },
        )
        self.assertEqual(status, 400)
        self.grouped.create.assert_not_called()

    def test_group_start_reports_home_error_if_trimmed_path_does_not_exist(self) -> None:
        with mock.patch.object(
            dashboard, "_request_repo_path", side_effect=[RuntimeError("unknown user"), Path("/missing")]
        ):
            status, body = self.srv.post("/api/requests", {**self.payload, "repo": "~unknown "})
        self.assertEqual(status, 400)
        self.assertIn("home directory", json.loads(body)["error"])

    def test_group_start_returns_json_when_settings_cannot_be_refreshed(self) -> None:
        with mock.patch.object(dashboard, "parse_config", side_effect=ConfigError("invalid current settings")):
            status, body = self.srv.post("/api/requests", self.payload)
        self.assertEqual(status, 500)
        self.assertIn("invalid current settings", json.loads(body)["error"])

    def test_group_start_preserves_an_explicit_relative_tilde_path(self) -> None:
        self.ws.add_repo("~/app")
        self.grouped.create.return_value = ({"id": "req-5"}, [{"id": "run-5", "status": "pending"}])
        with mock.patch.object(dashboard, "spawn"):
            status, _ = self.srv.post("/api/requests", {**self.payload, "repo": ".//~/app"})
        self.assertEqual(status, 202)
        self.grouped.create.assert_called_once_with(
            ".//~/app",
            ["team-a", "team-b"],
            base="main",
            local=False,
            include_untracked=False,
            config=self.grouped.config,
        )

    def test_group_start_accepts_exact_relative_tilde_checkout(self) -> None:
        checkout = self.ws.add_repo("~/app")
        self.grouped.create.return_value = ({"id": "req-tilde"}, [{"id": "run-tilde", "status": "pending"}])
        with mock.patch.object(dashboard, "spawn"):
            status, body = self.srv.post(
                "/api/requests",
                {
                    **self.payload,
                    "repo": "./~/app",
                    "exact_repo": True,
                    "expected_checkout": str(checkout.resolve()),
                },
            )
        self.assertEqual(status, 202, body)
        self.grouped.create.assert_called_once_with(
            "./~/app",
            ["team-a", "team-b"],
            base="main",
            local=False,
            include_untracked=False,
            config=self.grouped.config,
            expected_repository="~/app",
            expected_checkout=str(checkout.resolve()),
        )

    @unittest.skipIf(
        os.name == "nt" or os.pathconf("/", "PC_PATH_MAX") < 4096, "long paths exceed this platform's path limit"
    )
    def test_group_start_accepts_a_deep_exact_checkout_through_the_post_handler(self) -> None:
        relative = "projects/" + "/".join(["segment0000000000"] * 130)
        checkout = self.ws.add_repo(relative)
        payload = {
            **self.payload,
            "repo": relative,
            "exact_repo": True,
            "expected_checkout": str(checkout.resolve()),
        }
        self.assertGreater(len(json.dumps(payload).encode()), 4096)
        self.grouped.create.return_value = ({"id": "req-deep"}, [{"id": "run-deep", "status": "pending"}])
        with mock.patch.object(dashboard, "spawn"):
            status, body = self.srv.post("/api/requests", payload)
        self.assertEqual(status, 202, body)
        self.grouped.create.assert_called_once_with(
            relative,
            ["team-a", "team-b"],
            base="main",
            local=False,
            include_untracked=False,
            config=self.ws.config(),
            expected_repository=relative,
            expected_checkout=str(checkout.resolve()),
        )

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot end with spaces")
    def test_group_start_trims_a_tilde_path_only_when_its_literal_checkout_exists(self) -> None:
        self.ws.add_repo("~/app")
        self.grouped.create.return_value = ({"id": "req-6"}, [{"id": "run-6", "status": "pending"}])
        with mock.patch.object(dashboard, "spawn"):
            status, _ = self.srv.post("/api/requests", {**self.payload, "repo": "./~/app "})
        self.assertEqual(status, 202)
        self.grouped.create.assert_called_once_with(
            "./~/app",
            ["team-a", "team-b"],
            base="main",
            local=False,
            include_untracked=False,
            config=self.grouped.config,
        )

    def test_grouped_storage_errors_are_json_and_do_not_launch(self) -> None:
        self.grouped.create.side_effect = OSError("sync failed")
        self.grouped.add.side_effect = OSError("write failed")
        with mock.patch.object(dashboard, "spawn") as launch:
            for path, payload in (("/api/requests", self.payload), ("/api/requests/req-1/add", {"profile": "team-a"})):
                status, body = self.srv.post(path, payload)
                self.assertEqual(status, 500)
                self.assertIn("Could not save", json.loads(body)["error"])
            launch.assert_not_called()

    def test_polling_recovers_abandoned_attempts_off_the_request_path(self) -> None:
        run = {"id": "run-gone", "status": "running", "worker_pid": 100}
        store = mock.Mock()
        store.list.return_value = [{"id": "req-1"}]
        store.runs.return_value = [run]
        release = threading.Event()
        settled = []

        def settle(_state, _store, _request_id, attempt, *_args) -> dict:
            settled.append(attempt["id"])
            release.wait(5)
            return attempt

        def drained() -> None:
            deadline = time.monotonic() + 5
            while dashboard._RECOVERING and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(dashboard._RECOVERING)

        with (
            mock.patch.object(dashboard, "RequestStore", return_value=store),
            mock.patch.object(grouped_review, "pid_alive", return_value=False),
            mock.patch.object(dashboard, "settle_abandoned", side_effect=settle) as settle_mock,
        ):
            for _ in range(2):
                self.assertEqual(dashboard.request_metadata(self.ws.state, background=True)[0]["runs"], [run])
            release.set()
            drained()
            self.assertEqual(settled, ["run-gone"])
            settle_mock.side_effect = RuntimeError("daemon unavailable")
            with contextlib.redirect_stderr(io.StringIO()) as err:
                dashboard.request_metadata(self.ws.state, background=True)
                drained()
            self.assertIn("could not recover attempt run-gone: daemon unavailable", err.getvalue())
            with mock.patch.object(dashboard._RECOVERY_POOL, "submit", side_effect=RuntimeError("shutdown")):
                dashboard.request_metadata(self.ws.state, background=True)
            self.assertFalse(dashboard._RECOVERING)

    def test_reopening_dashboard_recovers_only_confirmed_abandoned_attempts(self) -> None:
        runs = [
            {"id": "run-gone", "status": "running", "worker_pid": 100},
            {"id": "launch-gone", "status": "pending", "launch_pid": 101},
            {"id": "launch-active", "status": "pending", "launch_pid": 102},
            {"id": "launch-legacy", "status": "pending"},
            {"id": "run-active", "status": "running", "worker_pid": 200},
            {"id": "run-complete", "status": "complete", "worker_pid": 300},
            {"id": "run-missing", "status": "running"},
            {"id": "run-zero", "status": "running", "worker_pid": 0},
        ]
        store = mock.Mock()
        store.list.return_value = [{"id": "req-1"}]
        store.runs.return_value = runs
        store.update_run.side_effect = lambda _request_id, run_id, **changes: {"id": run_id, **changes}
        with (
            mock.patch.object(dashboard, "RequestStore", return_value=store),
            mock.patch.object(grouped_review, "pid_alive", side_effect=lambda pid: pid in {102, 200}),
            mock.patch.object(docker, "remove_review_container", return_value=True),
            mock.patch.object(self.ws.state, "read_runs", wraps=self.ws.state.read_runs) as history,
        ):
            Server(self, self.ws, grouped=self.grouped)
            deadline = time.monotonic() + 5
            while dashboard._RECOVERING and time.monotonic() < deadline:
                time.sleep(0.01)
        # Each settled attempt reads history, then rereads it because its result was missing.
        self.assertEqual(history.call_count, 5)
        self.assertCountEqual(
            store.update_run.call_args_list,
            [
                mock.call(
                    "req-1",
                    run_id,
                    status="failure",
                    reason="Review worker exited. Retry the attempt.",
                    docker_cleanup_confirmed=True,
                    docker_create_inflight=False,
                    docker_create_uncertain=False,
                    docker_create_pid=None,
                    docker_create_started=None,
                )
                for run_id in ("run-gone", "launch-gone")
            ]
            + [
                mock.call(
                    "req-1",
                    "run-complete",
                    reason=None,
                    pending_reason=None,
                    docker_cleanup_confirmed=True,
                    docker_create_inflight=False,
                    docker_create_uncertain=False,
                    docker_create_pid=None,
                    docker_create_started=None,
                )
            ],
        )

    def test_actions_dispatch_or_report_errors(self) -> None:
        path = "/api/requests/req-1"
        attempts = [{"id": "run-2"}]
        self.grouped.add.return_value = attempts
        self.grouped.retry.return_value = attempts
        self.grouped.stop.return_value = {"run-1": True}
        with mock.patch.object(dashboard, "spawn") as launch:
            self.assertEqual(self.srv.post(path + "/add", {"profile": "team-a"})[0], 202)
            self.assertEqual(self.srv.post(path + "/retry/run-1")[0], 202)
            self.assertEqual(launch.call_count, 2)
        self.grouped.add.assert_called_once_with("req-1", "team-a", config=self.grouped.config)
        self.grouped.retry.assert_called_once_with("req-1", "run-1")
        with mock.patch.object(dashboard, "spawn", side_effect=OSError):
            self.assertEqual(self.srv.post(path + "/retry/run-1")[0], 500)
        self.assertEqual(self.srv.post(path + "/stop/run-1")[0], 200)
        self.grouped.stop.assert_called_once_with("req-1", "run-1")
        self.assertEqual(self.srv.post(path + "/stop")[0], 200)
        self.grouped.stop.assert_called_with("req-1", None)
        for bad in ({"profile": 5}, {"profile": ""}):
            self.assertEqual(self.srv.post(path + "/add", bad)[0], 400)
        for endpoint in ("/add/run-1", "/retry", "/stop/", "/unknown"):
            self.assertEqual(self.srv.post(path + endpoint)[0], 404)
        self.grouped.add.side_effect = ConfigError("unknown request")
        self.assertEqual(self.srv.post(path + "/add", {"profile": "team-b"})[0], 400)

    def test_the_worker_command_uses_the_saved_request_id(self) -> None:
        self.grouped.store.read.side_effect = None
        self.grouped.store.read.return_value = {"id": "req-saved"}
        self.grouped.add.return_value = self.grouped.retry.return_value = [{"id": "run-2"}]
        with mock.patch.object(dashboard, "spawn") as launch:
            for action, payload in (("add", {"profile": "team-a"}), ("retry/run-1", {})):
                self.assertEqual(self.srv.post(f"/api/requests/req-typed/{action}", payload)[0], 202)
                self.assertEqual(launch.call_args.args[0][1:4], ["request", "_execute", "req-saved"])

    def test_no_answer_says_what_exists_outside_the_root(self) -> None:
        outside = self.ws.base / "outside"
        (outside / "checkout/.git").mkdir(parents=True)
        (outside / "plain").mkdir()
        (outside / "a-file").write_text("", encoding="utf-8")
        self.srv = Server(self, self.ws, command_prefix=["fluffle"])
        names = ("checkout", "plain", "a-file", "missing")
        for endpoint, payload in (
            ("/api/start", {"profile": "team-a"}),
            ("/api/setup/mapping", {"profile": "team-a", "canonical_path": "/unused"}),
        ):
            answers = set()
            for name in names:
                status, body = self.srv.post(endpoint, {**payload, "repo": str(outside / name)})
                self.assertEqual(status, 400, body)
                answers.add(body.decode("utf-8").replace(name, "NAME"))
            self.assertEqual(len(answers), 1, answers)
        if os.name != "nt":  # Windows symlink creation can require Developer Mode
            (outside / "link").symlink_to(outside / "plain", target_is_directory=True)
        answers = set()
        for name in (*names, "link"):
            typed = str(outside / name)
            status, body = self.srv.post("/api/start", {"profile": "team-a", "repo": typed, "expected_checkout": typed})
            self.assertEqual(status, 400, body)
            answers.add(json.loads(body)["error"])
        self.assertEqual(answers, {f"repository must be inside the configured root: {self.ws.root}"})
        for endpoint in ("/api/suggest", "/api/owner-suggest"):
            answers = set()
            for name in names:
                status, body = self.srv.request("GET", f"{endpoint}?{urlencode({'repo': outside / name})}")
                self.assertFalse(json.loads(body)["valid"])
                answers.add(body.decode("utf-8").replace(name, "NAME"))
            self.assertEqual(len(answers), 1, answers)

    def test_add_reloads_settings_but_stop_does_not_require_valid_settings(self) -> None:
        attempts = [{"id": "run-2"}]
        self.grouped.add.return_value = attempts
        onboard.add_profile(self.ws.conf, "team-c", 5)
        with mock.patch.object(dashboard, "spawn"):
            status, _ = self.srv.post("/api/requests/req-1/add", {"profile": "team-c"})
        self.assertEqual(status, 202)
        current = self.grouped.add.call_args.kwargs["config"]
        self.assertIn("team-c", current.profiles)

        with mock.patch.object(dashboard, "parse_config", side_effect=ConfigError("bad settings")):
            status, _ = self.srv.post("/api/requests/req-1/add", {"profile": "team-a"})
            self.assertEqual(status, 500)
            self.grouped.stop.return_value = {"run-1": True}
            status, _ = self.srv.post("/api/requests/req-1/stop/run-1")
        self.assertEqual(status, 200)


class RetrySettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)
        repo = self.ws.root / "projects" / "app"
        repo.mkdir(parents=True, exist_ok=True)
        identity = ["-c", "user.name=Test", "-c", "user.email=test@example.com"]
        subprocess.run(
            ["git", "-C", str(repo), "init"], check=True, capture_output=True, env=git_checkout_environment()
        )
        subprocess.run(
            ["git", "-C", str(repo), *identity, "commit", "--allow-empty", "--no-gpg-sign", "-m", "base"],
            check=True,
            capture_output=True,
            env=git_checkout_environment(),
        )
        self.grouped = grouped_review.GroupedReviews(self.ws.config(), self.ws.state, "ctx", self.ws.base)
        self.request, (attempt,) = self.grouped.create("projects/app", ["team-a"], base="HEAD")
        self.grouped.store.update_run(
            self.request["id"],
            attempt["id"],
            status="failure",
            reason="Review worker exited. Retry the attempt.",
            docker_cleanup_confirmed=True,
            docker_create_inflight=False,
            docker_create_uncertain=False,
            docker_create_pid=None,
            docker_create_started=None,
        )
        self.run_id = attempt["id"]
        self.srv = Server(
            self,
            self.ws,
            command_prefix=["fluffle"],
            docker_context="ctx",
            grouped=self.grouped,
        )

    def test_retry_after_state_directory_changes_is_refused_without_a_new_attempt(self) -> None:
        self.ws.change_settings(state=str(self.ws.base / "state-new"))
        before = self.grouped.store.runs(self.request["id"])
        with mock.patch.object(dashboard, "spawn") as launch:
            status, body = self.srv.post(f"/api/requests/{self.request['id']}/retry/{self.run_id}")
        self.assertEqual(status, 500)
        self.assertIn("state directory changed", json.loads(body)["error"])
        launch.assert_not_called()
        self.assertEqual(self.grouped.store.runs(self.request["id"]), before)

    def test_stop_still_works_after_state_directory_changes(self) -> None:
        # The fixture's attempt is already terminal, so stop needs an outstanding one.
        outstanding, (pending,) = self.grouped.create("projects/app", ["team-a"], base="HEAD")
        self.ws.change_settings(state=str(self.ws.base / "state-new"))
        with mock.patch.object(dashboard, "spawn") as launch:
            status, body = self.srv.post(f"/api/requests/{outstanding['id']}/stop/{pending['id']}")
        self.assertEqual(status, 200, body)
        self.assertEqual(
            json.loads(body), {pending["id"]: {"stop_requested": True, "docker_confirmed": None, "status": "stopped"}}
        )
        launch.assert_not_called()
        stored = {run["id"]: run for run in self.grouped.store.runs(outstanding["id"])}
        self.assertEqual(stored[pending["id"]]["status"], "stopped")

    def test_retry_with_unchanged_settings_writes_one_attempt(self) -> None:
        with mock.patch.object(dashboard, "spawn") as launch:
            status, body = self.srv.post(f"/api/requests/{self.request['id']}/retry/{self.run_id}")
        self.assertEqual(status, 202, body)
        launch.assert_called_once()
        runs = self.grouped.store.runs(self.request["id"])
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[-1]["retry_of"], self.run_id)


class StartEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)

    def test_start_returns_json_when_settings_cannot_be_refreshed(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle"])
        with mock.patch.object(dashboard, "parse_config", side_effect=ConfigError("invalid current settings")):
            status, body = srv.post("/api/start", {"repo": "projects/app"})
        self.assertEqual(status, 500)
        self.assertIn("invalid current settings", json.loads(body)["error"])

    def test_start_rejects_nul_in_repository_path_as_json(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle"])
        status, body = srv.post("/api/start", {"repo": "projects/\u0000app"})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"], "Repository cannot contain NUL characters.")

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_start_stays_disabled_and_refuses_clicks_when_settings_are_invalid(self) -> None:
        update_code = dashboard._TEMPLATE.split("function updateStartButton()", 1)[1].split("\n}", 1)[0]
        click_code = dashboard._TEMPLATE.split('$("start-btn").addEventListener("click", () => {', 1)[1].split(
            '\n$("start-repo").addEventListener("keydown"', 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
const elements = {
  "start-repo": {value: "projects/app"},
  "start-btn": {disabled: false, addEventListener(_name, handler) { this.click = handler; }},
};
const $ = (id) => elements[id];
const DATA = {settings_error: "invalid settings", setup: {root: "/repos"}};
let checkedRepository = {input: "projects/app", root: "/repos"};
let startRootNeedsCheck = false, started = false, checkoutMessage = "";
function act() {}
function actCheckout(message) { checkoutMessage = message; }
function startReview() { started = true; }
"""
        assertions = (
            r"""
function updateStartButton()"""
            + update_code
            + r"""
}
$("start-btn").addEventListener("click", () => {"""
            + click_code
            + r"""
updateStartButton();
assert.equal(elements["start-btn"].disabled, true, "settings failure disables Start for a checked path");
elements["start-btn"].disabled = false;
elements["start-btn"].click();
assert.equal(started, false, "the click guard blocks Start while settings are invalid");
assert.match(checkoutMessage, /Restore the settings file/);
DATA.settings_error = "";
updateStartButton();
assert.equal(elements["start-btn"].disabled, false, "settings recovery restores a current checkout check");
checkedRepository = null;
updateStartButton();
assert.equal(elements["start-btn"].disabled, true, "settings recovery does not enable a stale checkout");
"""
        )
        result = subprocess.run(
            ["node", "-"], input=harness + assertions, text=True, capture_output=True, timeout=NODE_TIMEOUT, check=False
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_start_rejects_a_checkout_that_changed_after_inspection(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle"])
        with mock.patch.object(dashboard, "spawn") as spawn:
            status, body = srv.post(
                "/api/start",
                {"repo": "projects/app", "expected_checkout": str(self.ws.root / "projects" / "other")},
            )
        self.assertEqual(status, 400)
        self.assertIn("selected checkout changed", json.loads(body)["error"])
        spawn.assert_not_called()

    def test_start_requires_a_boolean_exact_repository_flag(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle"])
        status, body = srv.post("/api/start", {"repo": "projects/app", "exact_repo": "yes"})
        self.assertEqual(status, 400)
        self.assertIn("exact_repo must be a boolean", json.loads(body)["error"])

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot end with spaces")
    def test_exact_start_does_not_fall_back_to_a_trimmed_checkout(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle"])
        with mock.patch.object(dashboard, "spawn") as spawn:
            status, body = srv.post("/api/start", {"repo": "projects/app ", "profile": "team-a", "exact_repo": True})
        self.assertEqual(status, 400)
        self.assertIn("saved checkout no longer exists", json.loads(body)["error"])
        spawn.assert_not_called()

    def test_exact_rerun_without_a_confirmed_checkout_is_refused(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle"])
        with mock.patch.object(dashboard, "spawn") as spawn:
            status, body = srv.post(
                "/api/start",
                {
                    "repo": "projects/app",
                    "profile": "team-a",
                    "exact_repo": True,
                    "expected_root": str(self.ws.root.resolve()),
                },
            )
        self.assertEqual(status, 400)
        self.assertIn("Check the repository path again", json.loads(body)["error"])
        spawn.assert_not_called()

    def test_exact_rerun_refuses_a_same_key_checkout_from_another_root(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle"])
        old_checkout = self.ws.root / "old-root" / "projects" / "app"
        with mock.patch.object(dashboard, "spawn") as spawn:
            status, body = srv.post(
                "/api/start",
                {
                    "repo": "projects/app",
                    "profile": "team-a",
                    "exact_repo": True,
                    "expected_root": str(self.ws.root.resolve()),
                    "expected_checkout": str(old_checkout),
                },
            )
        self.assertEqual(status, 400)
        self.assertIn("selected checkout changed", json.loads(body)["error"])
        spawn.assert_not_called()

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot end with spaces")
    def test_start_prefers_an_exact_trailing_space_checkout(self) -> None:
        checkout = self.ws.add_repo("projects/app ")
        srv = Server(self, self.ws, command_prefix=["fluffle"])
        with mock.patch.object(dashboard, "spawn", return_value="launch-id") as spawn:
            status, body = srv.post(
                "/api/start",
                {
                    "repo": "projects/app ",
                    "profile": "team-a",
                    "expected_checkout": str(checkout.resolve()),
                    "exact_repo": True,
                },
            )
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["repo"], "projects/app ")
        self.assertEqual(spawn.call_args.args[0][-1], str(checkout.resolve()))

    def test_start_forwards_only_supported_review_scope(self) -> None:
        self.ws.add_repo("projects/app")
        srv = Server(self, self.ws, command_prefix=["fluffle"])
        scope = ["--base", "main", "--dir=-src", "--agent"]
        with mock.patch.object(dashboard, "spawn", return_value="launch-id") as spawn:
            status, body = srv.post("/api/start", {"repo": "projects/app", "profile": "team-a", "review_args": scope})
        self.assertEqual(status, 200, body)
        argv = spawn.call_args.args[0]
        self.assertEqual(argv[-4:], scope)
        self.assertIn(str((self.ws.root / "projects/app").resolve()), argv)

    def test_start_rejects_credentials_in_replay_scope(self) -> None:
        self.ws.add_repo("projects/app")
        srv = Server(self, self.ws, command_prefix=["fluffle"])
        status, body = srv.post(
            "/api/start", {"repo": "projects/app", "profile": "team-a", "review_args": ["--api-key", "private"]}
        )
        self.assertEqual(status, 400)
        self.assertIn("unsupported", json.loads(body)["error"])

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot end with spaces")
    def test_start_uses_trimmed_checkout_only_when_exact_path_is_missing(self) -> None:
        checkout = self.ws.root / "projects/app"
        srv = Server(self, self.ws, command_prefix=["fluffle"])
        with mock.patch.object(dashboard, "spawn", return_value="launch-id") as spawn:
            status, body = srv.post(
                "/api/start",
                {"repo": "projects/app ", "expected_checkout": str(checkout.resolve())},
            )
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["repo"], "projects/app")
        self.assertEqual(spawn.call_args.args[0][-1], str(checkout.resolve()))

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot end with spaces")
    def test_start_trims_an_absolute_path_only_when_exact_path_is_missing(self) -> None:
        checkout = self.ws.add_repo("projects/absolute")
        srv = Server(self, self.ws, command_prefix=["fluffle"])
        with mock.patch.object(dashboard, "spawn", return_value="launch-id") as spawn:
            status, body = srv.post(
                "/api/start",
                {"repo": f"{checkout} ", "profile": "team-a", "expected_checkout": str(checkout.resolve())},
            )
        self.assertEqual(status, 200, body)
        self.assertEqual(spawn.call_args.args[0][-1], str(checkout.resolve()))

    def test_start_continues_with_the_exact_path_if_trimmed_path_cannot_expand(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle"])
        selection = mock.Mock(repo=self.ws.root / "projects/missing ", rel="projects/missing ", profile="team-a")
        with (
            mock.patch.object(
                dashboard,
                "_request_repo_path",
                side_effect=[Path("projects/missing "), RuntimeError("trimmed path unavailable")],
            ) as request_path,
            mock.patch.object(dashboard.review, "select_repo", return_value=selection),
            mock.patch.object(dashboard, "spawn", return_value="launch-id") as spawn,
        ):
            status, body = srv.post("/api/start", {"repo": "projects/missing ", "profile": "team-a"})
        self.assertEqual(status, 200, body)
        self.assertEqual(request_path.call_count, 2)
        self.assertEqual(spawn.call_args.args[0][-1], str(self.ws.root / "projects/missing "))

    def test_start_rejects_a_trimmed_path_that_is_not_a_checkout(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle"])
        with mock.patch.object(dashboard, "spawn") as spawn:
            status, body = srv.post("/api/start", {"repo": "projects/missing ", "profile": "team-a"})
        self.assertEqual(status, 400)
        self.assertIn("does not exist", json.loads(body)["error"])
        spawn.assert_not_called()

    def test_start_rejects_a_non_text_expected_checkout(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle"])
        self.assertEqual(srv.post("/api/start", {"repo": "projects/app", "expected_checkout": ["path"]})[0], 400)

    def test_start_rejects_a_relative_checkout_when_the_displayed_root_changed(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle"])
        changed_root = self.ws.base / "moved-code"
        changed_root.mkdir()
        self.ws.write_settings(f"root {changed_root}\nstate {self.ws.state_dir}\nprofile team-a 2\nprofile team-b 2\n")
        with mock.patch.object(dashboard, "spawn") as spawn:
            status, body = srv.post("/api/start", {"repo": "projects/app", "expected_root": str(self.ws.root)})
        self.assertEqual(status, 400)
        self.assertIn("root changed", json.loads(body)["error"])
        spawn.assert_not_called()

    def test_start_rejects_a_non_text_expected_root(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle"])
        self.assertEqual(srv.post("/api/start", {"repo": "projects/app", "expected_root": ["path"]})[0], 400)

    def test_repo_must_be_text_and_profile_must_be_text(self) -> None:
        srv = Server(self, self.ws, command_prefix=["python3"])
        self.assertEqual(srv.post("/api/start", {"repo": "   "})[0], 400)
        self.assertEqual(srv.post("/api/start", {"repo": 5})[0], 400)
        self.assertEqual(srv.post("/api/start", {"repo": "projects/app", "profile": 3})[0], 400)

    def test_full_local_target_still_launches_review(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle-cmd"])
        self.ws.stamp("team-a", 2)
        with mock.patch.object(dashboard, "spawn", return_value="launch-id") as spawn:
            status, body = srv.post("/api/start", {"repo": "projects/app", "expected_root": str(self.ws.root)})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["launch"], "launch-id")
        spawn.assert_called_once()

    def test_start_resolves_literal_tilde_inside_repository_root(self) -> None:
        repo = self.ws.add_repo("~/app")
        self.ws.append_settings("repo ~/app team-a\n")
        srv = Server(self, self.ws, command_prefix=["fluffle-cmd"])
        with mock.patch.object(dashboard, "spawn", return_value="launch-id") as spawn:
            status, _body = srv.post("/api/start", {"repo": "./~/app"})
        self.assertEqual(status, 200)
        self.assertEqual(Path(spawn.call_args.args[0][-1]), repo.resolve())

    def test_start_fallback_uses_current_mapping_when_one_exists(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle-cmd"])
        with mock.patch.object(dashboard, "spawn", return_value="launch-id"):
            status, body = srv.post(
                "/api/start",
                {
                    "repo": "projects/app",
                    "fallback_profile": "team-b",
                    "fallback_checkout": str(self.ws.add_repo("projects/app").resolve()),
                },
            )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["profile"], "team-a")

    def test_starts_compare_paths_with_is_checkout(self) -> None:
        # Path equality ignores case on Windows, so each comparison has to go through is_checkout.
        checkout = str(self.ws.add_repo("projects/unmapped").resolve())
        repo = {"repo": "projects/unmapped", "profile": "team-a"}
        root = {"expected_root": str(self.ws.root.resolve())}
        fallback = {"repo": "projects/unmapped", "fallback_profile": "team-b", "fallback_checkout": checkout}
        grouped = {"repo": "projects/unmapped", "profiles": ["team-a"], "base": "main"}
        srv = Server(self, self.ws, command_prefix=["fluffle-cmd"], grouped=mock.Mock())
        with (
            mock.patch.object(onboard, "is_checkout", return_value=False),
            mock.patch.object(dashboard, "spawn") as spawn,
        ):
            for path, body, message in (
                ("/api/start", {**repo, **root}, "root changed"),
                ("/api/start", {**repo, "expected_checkout": checkout}, "selected checkout changed"),
                ("/api/start", fallback, "projects/unmapped"),
                ("/api/requests", {**grouped, **root}, "root changed"),
                ("/api/requests", {**grouped, "exact_repo": True, "expected_checkout": checkout}, "checkout changed"),
            ):
                with self.subTest(path=path, message=message):
                    status, answer = srv.post(path, body)
                    self.assertEqual(status, 400, answer)
                    self.assertIn(message, json.loads(answer)["error"])
        spawn.assert_not_called()

    def test_start_uses_fallback_for_an_unmapped_repository(self) -> None:
        self.ws.add_repo("projects/unmapped")
        srv = Server(self, self.ws, command_prefix=["fluffle-cmd"])
        with mock.patch.object(dashboard, "spawn", return_value="launch-id"):
            status, body = srv.post(
                "/api/start",
                {
                    "repo": "projects/unmapped",
                    "fallback_profile": "team-b",
                    "fallback_checkout": str((self.ws.root / "projects/unmapped").resolve()),
                },
            )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["profile"], "team-b")

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_start_resolves_a_symlink_alias_once_before_applying_fallback(self) -> None:
        alias = self.ws.root / "projects" / "alias"
        first = self.ws.root / "projects" / "unmapped"
        second = self.ws.root / "projects" / "app"
        self.ws.add_repo("projects/unmapped")
        alias.symlink_to(first, target_is_directory=True)
        srv = Server(self, self.ws, command_prefix=["fluffle-cmd"])
        original_realpath = os.path.realpath
        alias_resolutions = 0

        def realpath(path: object, **kwargs: object) -> str:  # Path.resolve uses it too
            nonlocal alias_resolutions
            if str(path) == str(alias):
                alias_resolutions += 1
                return str(first if alias_resolutions == 1 else second)
            return original_realpath(path, **kwargs)

        selection = mock.Mock(repo=first, rel="projects/unmapped", profile="team-b")
        with (
            mock.patch.object(os.path, "realpath", realpath),
            mock.patch.object(dashboard.review, "select_repo", return_value=selection) as select_repo,
            mock.patch.object(dashboard, "spawn", return_value="launch-id"),
        ):
            status, body = srv.post(
                "/api/start",
                {
                    "repo": "projects/alias",
                    "fallback_profile": "team-b",
                    "fallback_checkout": str(first),
                },
            )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["profile"], "team-b")
        self.assertEqual(alias_resolutions, 1)
        self.assertEqual(select_repo.call_args.args[1], str(first))

    def test_start_returns_json_when_home_path_cannot_be_resolved(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle-cmd"])
        with mock.patch.object(dashboard, "_request_repo_path", side_effect=RuntimeError):
            status, body = srv.post("/api/start", {"repo": "~missing/app"})
        self.assertEqual(status, 400)
        self.assertIn("home directory", json.loads(body)["error"])

    def test_start_uses_trimmed_path_when_home_expansion_fails(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle-cmd"])
        checkout = self.ws.root / "projects/app"
        with (
            mock.patch.object(
                dashboard,
                "_request_repo_path",
                side_effect=[RuntimeError("padded home expansion failed"), Path("projects/app")],
            ) as request_path,
            mock.patch.object(dashboard, "spawn", return_value="launch-id") as spawn,
        ):
            status, body = srv.post(
                "/api/start",
                {"repo": "projects/app ", "profile": "team-a", "expected_checkout": str(checkout.resolve())},
            )
        self.assertEqual(status, 200, body)
        self.assertEqual(request_path.call_count, 2)
        self.assertEqual(spawn.call_args.args[0][-1], str(checkout.resolve()))

    def test_start_reports_home_error_when_both_padded_expansions_fail(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle-cmd"])
        with mock.patch.object(dashboard, "_request_repo_path", side_effect=RuntimeError):
            status, body = srv.post("/api/start", {"repo": "~missing/app "})
        self.assertEqual(status, 400)
        self.assertIn("home directory", json.loads(body)["error"])

    def test_start_returns_json_when_checkout_resolution_hits_symlink_loop(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle-cmd"])
        original_resolve = Path.resolve

        def resolve(path: Path, *args, **kwargs):
            if path == self.ws.root / "projects/loop":
                raise RuntimeError("symlink loop")
            return original_resolve(path, *args, **kwargs)

        with mock.patch.object(Path, "resolve", resolve):
            status, body = srv.post("/api/start", {"repo": "projects/loop"})
        self.assertEqual(status, 400)
        self.assertIn("symlink loop", json.loads(body)["error"].lower())

    def test_start_rejects_non_text_fallback_profile(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle-cmd"])
        status, body = srv.post("/api/start", {"repo": "projects/app", "fallback_profile": 3})
        self.assertEqual(status, 400)
        self.assertIn("fallback_profile", json.loads(body)["error"])

    def test_start_rejects_non_text_fallback_checkout(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle-cmd"])
        status, body = srv.post(
            "/api/start",
            {"repo": "projects/app", "fallback_profile": "team-b", "fallback_checkout": 3},
        )
        self.assertEqual(status, 400)
        self.assertIn("fallback_checkout", json.loads(body)["error"])

    def test_start_ignores_a_fallback_for_a_different_checkout(self) -> None:
        self.ws.add_repo("projects/unmapped")
        srv = Server(self, self.ws, command_prefix=["fluffle-cmd"])
        status, body = srv.post(
            "/api/start",
            {
                "repo": "projects/unmapped",
                "fallback_profile": "team-b",
                "fallback_checkout": str((self.ws.root / "projects/app").resolve()),
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("has no profile mapping", json.loads(body)["error"])

    def test_start_fallback_does_not_change_outside_root_error(self) -> None:
        outside = self.ws.base / "external"
        (outside / ".git").mkdir(parents=True)
        srv = Server(self, self.ws, command_prefix=["fluffle-cmd"])
        status, body = srv.post("/api/start", {"repo": str(outside), "fallback_profile": "team-b"})
        self.assertEqual(status, 400)
        self.assertIn("inside the configured root", json.loads(body)["error"])

    def test_start_without_a_launch_command_is_a_server_error(self) -> None:
        srv = Server(self, self.ws, command_prefix=None)
        status, body = srv.post("/api/start", {"repo": "projects/app"})
        self.assertEqual(status, 500)
        self.assertIn(b"launch command", body)

    def test_start_launches_a_review_and_names_the_profile(self) -> None:
        srv = Server(self, self.ws, command_prefix=["fluffle-cmd"])
        with mock.patch.object(dashboard, "spawn", return_value="20261202T000000000000Z") as spawn:
            status, body = srv.post("/api/start", {"repo": "projects/app", "profile": "team-a"})
        self.assertEqual(status, 200)
        argv = spawn.call_args.args[0]
        self.assertEqual(argv[:1], ["fluffle-cmd"])
        self.assertIn("--profile=team-a", argv)
        data = json.loads(body)
        self.assertEqual(data["profile"], "team-a")
        self.assertEqual(data["launch"], "20261202T000000000000Z")

    def test_unknown_repo_path_is_refused(self) -> None:
        srv = Server(self, self.ws, command_prefix=["python3"])
        status, _body = srv.post("/api/start", {"repo": "projects/nowhere"})
        self.assertEqual(status, 400)


class LaunchEndpointTests(unittest.TestCase):
    """The launch endpoint: the page asks whether the runner accepted or refused a start."""

    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.srv = Server(self, self.ws, command_prefix=["python3"])
        dashboard._LAUNCHES.clear()
        self.addCleanup(dashboard._LAUNCHES.clear)

    def register(self, launch_id: str = "launch-1", *, returncode=None, text: str = "", pid=None) -> mock.Mock:
        log = self.ws.base / "launches" / f"{launch_id}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(text, encoding="utf-8")
        proc = mock.Mock()
        proc.poll.return_value = returncode
        proc.pid = os.getpid() if pid is None else pid
        dashboard._remember_launch(launch_id, log, proc)
        return proc

    def outcome(self, launch_id: str = "launch-1") -> dict:
        status, body = self.srv.request("GET", f"/api/launch/{launch_id}")
        self.assertEqual(status, 200)
        return json.loads(body)

    def test_unknown_launch_is_not_found(self) -> None:
        self.assertEqual(self.srv.request("GET", "/api/launch/nope")[0], 404)

    def test_invalid_launch_id_is_not_found(self) -> None:
        self.assertEqual(self.srv.request("GET", "/api/launch/..%2Fetc")[0], 404)

    def test_a_running_launch_without_a_live_entry_is_starting(self) -> None:
        self.register(returncode=None, pid=999999999)
        self.ws.state.mark_running(
            "20261201T120000Z-32-32",
            {
                "profile": "team-a",
                "repository": "projects/app",
                "branch": "main",
                "started_at_utc": utc_iso(),
                "pid": os.getpid(),
            },
        )
        self.assertEqual(self.outcome()["status"], "starting")

    def test_a_live_entry_that_is_not_admitted_yet_is_starting(self) -> None:
        rid = "launch-1"
        self.register(returncode=None)
        self.ws.state.mark_running(
            rid,
            {
                "profile": "team-a",
                "repository": "projects/app",
                "branch": "main",
                "started_at_utc": utc_iso(),
                "pid": os.getpid(),
            },
        )
        self.assertEqual(self.outcome()["status"], "starting")

    def test_a_running_launch_in_the_live_list_is_accepted_once_admitted(self) -> None:
        rid = "launch-1"
        self.register(returncode=None)
        self.ws.state.mark_running(
            rid,
            {
                "profile": "team-a",
                "repository": "projects/app",
                "branch": "main",
                "started_at_utc": utc_iso(),
                "pid": os.getpid(),
            },
        )
        self.ws.state.running_log(rid).write_text("Connecting...\nAdmitted: 1/5 reviews this hour.\n", encoding="utf-8")
        data = self.outcome()
        self.assertEqual(data["status"], "accepted")
        self.assertEqual(data["request_id"], rid)

    def test_a_refused_launch_reports_the_reason_and_next_slot(self) -> None:
        self.register(
            returncode=75,
            text="Profile 'team-a' allowance used (2/2 this hour). Next slot in about 30 minute(s).\n",
        )
        data = self.outcome()
        self.assertEqual(data["status"], "refused")
        self.assertIn("Next slot", data["error"])

    def test_a_finished_launch_reports_success(self) -> None:
        self.register(
            returncode=0,
            text="Admitted: 1/5 reviews this hour.\nSaved review: x\nReview success (exit 0). Request id: abc\n",
        )
        data = self.outcome()
        self.assertEqual(data["status"], "finished")
        self.assertTrue(data["ok"])
        self.assertEqual(data["error"], "")

    def test_a_finished_launch_can_be_admitted_without_console_output_or_prior_poll(self) -> None:
        self.register(returncode=0)
        log = self.ws.state.retained_log("launch-1")
        log.parent.mkdir(parents=True)
        log.write_text("Admitted: 1/5 reviews this hour.\n", encoding="utf-8")
        self.assertEqual(self.outcome(), {"status": "finished", "ok": True, "error": ""})

    def test_a_failed_launch_reports_the_reason_before_its_summary(self) -> None:
        self.register(
            returncode=1,
            text="Admitted: 1/5 reviews this hour.\nerror: docker failed\nReview failure (exit 1). Request id: abc\n",
        )
        data = self.outcome()
        self.assertEqual(data["status"], "finished")
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"], "error: docker failed")

    def test_a_container_quota_refusal_is_refused_not_finished(self) -> None:
        # The runner prints a request id, but the container refused before admission: no slot was spent.
        self.register(
            returncode=75,
            text="Profile 'team-a' allowance used (5/5 this hour). Next slot in about 4 minute(s).\n"
            "Review failure (exit 75). Request id: abc\n",
        )
        data = self.outcome()
        self.assertEqual(data["status"], "refused")
        self.assertIn("Next slot in about 4 minute(s)", data["error"])

    def test_provider_limit_reports_the_reason_even_with_a_saved_report(self) -> None:
        self.register(
            returncode=76,
            text="Admitted: 4/3 reviews this hour.\n"
            "CodeRabbit's own review limit is reached for team-a. It resets at 2026-12-04T09:00:00Z.\n"
            "Saved review: report.txt\nReview rate_limited (exit 76). Request id: launch-1\n",
        )
        data = self.outcome()
        self.assertFalse(data["ok"])
        self.assertIn("It resets at", data["error"])

    def test_a_launch_with_no_output_reports_a_generic_reason(self) -> None:
        self.register(returncode=2)
        data = self.outcome()
        self.assertEqual(data["status"], "refused")
        self.assertIn("without a message", data["error"])

    def test_a_launch_whose_log_is_missing_reports_a_generic_reason(self) -> None:
        self.register(returncode=2)
        (self.ws.base / "launches" / "launch-1.log").unlink()
        data = self.outcome()
        self.assertEqual(data["status"], "refused")
        self.assertIn("without a message", data["error"])

    def test_worker_exit_only_settles_its_pending_and_running_attempts(self) -> None:
        store = mock.Mock()
        store.runs.return_value = [
            {"id": "pending", "status": "pending"},
            {"id": "transferred", "status": "pending", "launch_pid": 20},
            {"id": "owned", "status": "running", "worker_pid": 10},
            {"id": "competing", "status": "running", "worker_pid": 20},
            {"id": "done", "status": "complete", "worker_pid": 10},
            {"id": "unrelated", "status": "pending"},
        ]
        with mock.patch.object(docker, "remove_review_container", return_value=True):
            dashboard.settle_worker_failure(
                self.ws.state,
                store,
                "request-1",
                {"pending", "transferred", "owned", "competing", "done"},
                "startup failed",
                10,
            )
        self.assertEqual(
            store.update_run.call_args_list,
            [
                mock.call(
                    "request-1",
                    "pending",
                    status="failure",
                    reason="startup failed",
                    docker_cleanup_confirmed=True,
                    docker_create_inflight=False,
                    docker_create_uncertain=False,
                    docker_create_pid=None,
                    docker_create_started=None,
                ),
                mock.call(
                    "request-1",
                    "owned",
                    status="failure",
                    reason="startup failed",
                    docker_cleanup_confirmed=True,
                    docker_create_inflight=False,
                    docker_create_uncertain=False,
                    docker_create_pid=None,
                    docker_create_started=None,
                ),
            ],
        )

    def test_a_summary_alone_is_its_own_reason(self) -> None:
        self.register(returncode=1, text="Review failure (exit 1). Request id: abc\n")
        data = self.outcome()
        self.assertEqual(data["error"], "Review failure (exit 1). Request id: abc")

    def test_old_launches_are_evicted(self) -> None:
        with mock.patch.object(dashboard, "_LAUNCH_KEEP", 1):
            self.register("launch-1", returncode=0)
            self.register("launch-2", returncode=0)
        self.assertNotIn("launch-1", dashboard._LAUNCHES)
        self.assertIn("launch-2", dashboard._LAUNCHES)

    def test_concurrent_launches_keep_the_registry_bounded_during_pruning(self) -> None:
        log_dir = self.ws.base / "launches"
        log_dir.mkdir()
        start = threading.Barrier(8)
        proc = mock.Mock()

        def register_launches(worker: int) -> None:
            start.wait(timeout=5)
            for index in range(20):
                launch_id = f"launch-{worker}-{index}"
                dashboard._remember_launch(launch_id, log_dir / f"{launch_id}.log", proc)
                dashboard._prune_launch_logs(log_dir)

        with mock.patch.object(dashboard, "_LAUNCH_KEEP", 4), ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(register_launches, range(8)))
        self.assertEqual(len(dashboard._LAUNCHES), 4)
        for launch_id, (log_path, child) in dashboard._LAUNCHES.items():
            self.assertEqual(log_path.stem, launch_id)
            self.assertIs(child, proc)


class StopEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.srv = Server(self, self.ws, command_prefix=["python3"], docker_context="ctx")

    def entry(self, rid: str, **extra) -> None:
        info = {
            "profile": "team-a",
            "repository": "projects/app",
            "branch": "main",
            "started_at_utc": utc_iso(),
            "pid": os.getpid(),
            "request_id": rid,
        }
        info.update(extra)
        self.ws.state.mark_running(rid, info)

    def test_stop_of_a_running_container_uses_the_context(self) -> None:
        rid = "20261201T120000Z-11-11"
        self.entry(rid)
        with mock.patch.object(docker, "stop_container") as stop:
            status, body = self.srv.post(f"/api/stop/{rid}")
        self.assertEqual(status, 200)
        stop.assert_called_once_with("ctx", f"fluffle-{rid}")
        self.assertIn(b"container", body)

    def test_stop_refuses_an_entry_recorded_for_another_review(self) -> None:
        rid = "20261201T120000Z-12-12"
        self.entry(rid)
        entry = self.ws.state.running_dir() / f"{rid}.json"
        entry.write_text(entry.read_text(encoding="utf-8").replace(rid, "another"), encoding="utf-8")
        with mock.patch.object(docker, "stop_container") as stop:
            self.assertEqual(self.srv.post(f"/api/stop/{rid}")[0], 404)
        stop.assert_not_called()

    def test_running_now_stop_routes_grouped_runs_through_the_pinned_target(self) -> None:
        rid = "run-" + "1" * 32
        self.entry(rid)
        manager = mock.Mock()
        attempt = {"stop_requested": True, "docker_confirmed": False, "status": "running"}
        manager.stop_run.return_value = attempt
        server = Server(self, self.ws, command_prefix=["python3"], docker_context="changed-context", grouped=manager)
        with mock.patch.object(dashboard.review, "stop_running") as legacy_stop:
            status, body = server.post(f"/api/stop/{rid}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True, "attempt": attempt})
        manager.stop_run.assert_called_once_with(rid)
        legacy_stop.assert_not_called()

    def test_grouped_stop_falls_back_when_the_attempt_is_not_found(self) -> None:
        rid = "run-" + "2" * 32
        self.entry(rid)
        manager = mock.Mock()
        manager.stop_run.return_value = None
        server = Server(self, self.ws, command_prefix=["python3"], docker_context="ctx", grouped=manager)
        with mock.patch.object(dashboard.review, "stop_running", return_value=True) as stop:
            status, _body = server.post(f"/api/stop/{rid}")
        self.assertEqual(status, 200)
        stop.assert_called_once_with(self.ws.state, "ctx", rid)

    def test_grouped_stop_reports_when_the_attempt_is_no_longer_active(self) -> None:
        rid = "run-" + "3" * 32
        self.entry(rid)
        manager = mock.Mock()
        attempt = {"stop_requested": False, "docker_confirmed": None, "status": "complete"}
        manager.stop_run.return_value = attempt
        server = Server(self, self.ws, command_prefix=["python3"], docker_context="ctx", grouped=manager)
        with mock.patch.object(dashboard.review, "stop_running") as legacy_stop:
            status, body = server.post(f"/api/stop/{rid}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True, "attempt": attempt})
        legacy_stop.assert_not_called()

    def test_stop_that_docker_does_not_confirm_is_a_retryable_conflict(self) -> None:
        rid = "20261201T120000Z-13-13"
        self.entry(rid)
        with mock.patch.object(docker, "stop_container", return_value=False):
            status, body = self.srv.post(f"/api/stop/{rid}")
        self.assertEqual(status, 409)
        self.assertIn(b"try stop again", body.lower())

    def test_stop_of_a_queued_review_writes_a_cancel_marker_for_its_runner(self) -> None:
        rid = "20261201T120000Z-12-12"
        self.entry(rid, status="waiting")
        status, body = self.srv.post(f"/api/stop/{rid}")
        self.assertEqual(status, 200)
        self.assertIn(b"queued review", body)
        self.assertTrue(self.ws.state.cancel_requested(rid))

    def test_stop_during_offline_checks_acknowledges_cancellation(self) -> None:
        rid = "20261201T120000Z-12-12"
        (self.ws.state.root / "reviewers.toml").write_text("", encoding="utf-8")

        def check(plan, state, repo, cancel, include_untracked, base, **kwargs):
            status, body = self.srv.post(f"/api/stop/{rid}")
            self.assertEqual(status, 200)
            self.assertIn(b"queued review", body)
            self.assertTrue(cancel.is_set())
            return {}

        with (
            mock.patch.object(policy.CheckSet, "run", side_effect=check),
            mock.patch.object(docker, "build_image"),
            mock.patch.object(docker, "stop_container") as stop,
            mock.patch.object(docker, "run_container") as launch,
        ):
            rc = review.run_review(
                self.ws.config(),
                self.ws.state,
                repo_arg=str(self.ws.root / "projects/app"),
                profile_override=None,
                wait=False,
                dry_run=False,
                max_files=150,
                review_args=[],
                docker_context="ctx",
                source_dir=Path("."),
                request_id=rid,
            )
        self.assertEqual(rc, review.EXIT_INTERRUPTED)
        self.assertIsNone(self.ws.state.running_info(rid))
        stop.assert_not_called()
        launch.assert_not_called()

    def test_stop_after_the_review_started_stops_its_container_instead(self) -> None:
        rid = "20261201T120000Z-13-13"
        self.entry(rid, status="waiting")
        with (
            mock.patch.object(type(self.ws.state), "stop_queued", return_value=False),
            mock.patch.object(docker, "stop_container", return_value=True) as stop,
        ):
            status, body = self.srv.post(f"/api/stop/{rid}")
        self.assertEqual(status, 200)
        self.assertIn(b"container", body)
        stop.assert_called_once()

    def test_stop_of_an_unknown_review_is_not_found(self) -> None:
        status, _ = self.srv.post("/api/stop/20261201T120000Z-14-14")
        self.assertEqual(status, 404)
        status, _ = self.srv.post("/api/stop/not-an-id")
        self.assertEqual(status, 404)


class DockerContextRestartTests(unittest.TestCase):
    """A changed 'context' setting in the settings file needs a restart, unless the context is overridden."""

    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.ws.append_settings("context ctx-a\n")
        self.original = self.ws.conf.read_text(encoding="utf-8")
        self.changed = self.original.replace('context = "ctx-a"', 'context = "ctx-b"')
        self.assertNotEqual(self.changed, self.original)
        self.grouped = grouped_review.GroupedReviews(self.ws.config(), self.ws.state, "ctx-a", self.ws.base)

    def server(self, *, override: bool = False) -> Server:
        return Server(
            self,
            self.ws,
            config=self.ws.config(),
            command_prefix=["fluffle"],
            docker_context="ctx-a",
            grouped=self.grouped,
            docker_context_override=override,
        )

    def test_changed_context_is_refused_on_refresh(self) -> None:
        srv = self.server()
        self.ws.conf.write_text(self.changed, encoding="utf-8")
        data = json.loads(srv.request("GET", "/api/data")[1])
        self.assertIn("the Docker context changed in the settings file", data["settings_error"])
        with mock.patch.object(docker, "probe_status") as probe:
            status, body = srv.post("/api/setup/status", {"profile": "team-a"})
        self.assertEqual(status, 500)
        self.assertIn("Docker context changed", json.loads(body)["error"])
        probe.assert_not_called()

    def test_changed_context_refuses_a_setup_save_and_leaves_the_file_unchanged(self) -> None:
        srv = self.server()
        self.ws.conf.write_text(self.changed, encoding="utf-8")
        status, body = srv.post("/api/setup/profile", {"profile": "fresh", "limit": 3})
        self.assertEqual(status, 400)
        self.assertIn("Docker context changed", json.loads(body)["error"])
        self.assertEqual(self.ws.conf.read_text(encoding="utf-8"), self.changed)

    def test_unchanged_context_is_accepted(self) -> None:
        srv = self.server()
        data = json.loads(srv.request("GET", "/api/data")[1])
        self.assertNotIn("settings_error", data)
        status, body = srv.post("/api/setup/profile", {"profile": "fresh", "limit": 3})
        self.assertEqual(status, 200, body)

    def test_changed_context_with_an_override_is_accepted(self) -> None:
        srv = self.server(override=True)
        self.ws.conf.write_text(self.changed, encoding="utf-8")
        data = json.loads(srv.request("GET", "/api/data")[1])
        self.assertNotIn("settings_error", data)
        status, body = srv.post("/api/setup/profile", {"profile": "fresh", "limit": 3})
        self.assertEqual(status, 200, body)

    def test_stop_and_history_still_work_after_a_refused_context_change(self) -> None:
        srv = self.server()
        rid = "20261201T120000Z-11-11"
        self.ws.state.mark_running(
            rid,
            {
                "profile": "team-a",
                "repository": "projects/app",
                "branch": "main",
                "started_at_utc": utc_iso(),
                "pid": os.getpid(),
                "request_id": rid,
            },
        )
        self.ws.conf.write_text(self.changed, encoding="utf-8")
        with mock.patch.object(dashboard.review, "stop_running", return_value=True) as stop:
            status, body = srv.post(f"/api/stop/{rid}", {})
        self.assertEqual(status, 200, body)
        stop.assert_called_once_with(self.ws.state, "ctx-a", rid)
        status, body = srv.request("GET", "/api/data")
        self.assertEqual(status, 200)
        self.assertIn("the Docker context changed", json.loads(body)["settings_error"])

    def test_startup_refuses_a_context_change_made_after_the_caller_parsed_settings(self) -> None:
        config = onboard.parse_config(self.ws.conf)
        self.assertEqual(config.docker_context, "ctx-a")
        self.ws.conf.write_text(self.changed, encoding="utf-8")
        grouped = grouped_review.GroupedReviews(config, self.ws.state, "ctx-a", self.ws.base)
        dashboard.make_handler(
            config,
            self.ws.state,
            UTC,
            8765,
            docker_context="ctx-a",
            command_prefix=["fluffle", "--docker-context", "ctx-a"],
            grouped=grouped,
        )
        # The start-up re-read is refused, so the caller's config and its context stay in place.
        self.assertIs(grouped.config, config)
        self.assertEqual(grouped.config.docker_context, "ctx-a")
        srv = Server(
            self,
            self.ws,
            config=config,
            command_prefix=["fluffle"],
            docker_context="ctx-a",
            grouped=grouped,
        )
        data = json.loads(srv.request("GET", "/api/data")[1])
        self.assertIn("the Docker context changed in the settings file", data["settings_error"])

    def test_profile_write_rechecks_context_at_publication(self) -> None:
        srv = self.server()
        real_write_atomic = onboard._write_atomic

        def change_before_publication(path: Path, text: str, **kwargs):
            if path.resolve() == self.ws.conf.resolve():
                self.ws.conf.write_text(self.changed, encoding="utf-8")
            return real_write_atomic(path, text, **kwargs)

        with mock.patch.object(onboard, "_write_atomic", side_effect=change_before_publication):
            status, body = srv.post("/api/setup/profile", {"profile": "fresh", "limit": 3})
        self.assertEqual(status, 400, body)
        self.assertIn("Docker context changed", json.loads(body)["error"])
        self.assertEqual(self.ws.conf.read_text(encoding="utf-8"), self.changed)
        self.assertNotIn("profiles.fresh", self.ws.conf.read_text(encoding="utf-8"))


class SetupEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)
        # Settings without a 'state' record use the default location, which this workspace's state folder is.
        default_state = mock.patch("fluffle.cli.user_state_dir", return_value=self.ws.state_dir)
        default_state.start()
        self.addCleanup(default_state.stop)
        self.config = self.ws.config()
        self.grouped = grouped_review.GroupedReviews(self.config, self.ws.state, "ctx", self.ws.base)
        self.srv = Server(
            self,
            self.ws,
            command_prefix=["fluffle", "--docker-context", "ctx"],
            docker_context="ctx",
            grouped=self.grouped,
        )

    def test_changed_state_directory_requires_dashboard_restart(self) -> None:
        self.ws.change_settings(state=str(self.ws.base / "state-new"))
        data = json.loads(self.srv.request("GET", "/api/data")[1])
        self.assertIn("restart the dashboard", data["settings_error"])
        status, body = self.srv.post("/api/requests/req-1/add", {"profile": "team-a"})
        self.assertEqual(status, 500)
        self.assertIn("state directory changed", json.loads(body)["error"])

    def test_state_directory_override_allows_settings_reload(self) -> None:
        self.ws.change_settings(state=str(self.ws.base / "state-new"))
        srv = Server(
            self,
            self.ws,
            config=self.config,
            state_dir_override=self.ws.state.root,
            command_prefix=["fluffle"],
            grouped=self.grouped,
        )
        data = json.loads(srv.request("GET", "/api/data")[1])
        self.assertNotIn("settings_error", data)
        self.assertEqual(data["profiles"][0]["name"], "team-a")
        status, _ = srv.post("/api/setup/profile", {"profile": "fresh", "limit": 3})
        self.assertEqual(status, 200)

    def test_state_directory_override_starts_without_resolving_default_state_dir(self) -> None:
        from fluffle.config import parse_config

        # No 'state' record, so the default state location would be the only thing resolving home.
        conf = self.ws.base / "no-state.toml"
        conf.write_text(toml_settings(f"root {self.ws.root}\nprofile team-a 2\n"), encoding="utf-8")
        config = parse_config(conf)
        self.assertIsNone(config.state_dir)
        with mock.patch("fluffle.cli.user_state_dir", side_effect=RuntimeError("home unavailable")):
            srv = Server(
                self,
                self.ws,
                config=config,
                state_dir_override=self.ws.state.root,
                command_prefix=["fluffle"],
                grouped=self.grouped,
            )
            status, body = srv.request("GET", "/api/data")
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)["profiles"][0]["name"], "team-a")

    def test_setup_save_rechecks_state_directory_before_writing(self) -> None:
        moved_root = self.ws.base / "moved-code"
        moved_root.mkdir()
        changed = self.ws.change_settings(state=str(self.ws.base / "state-new"), root=str(moved_root))
        status, body = self.srv.post("/api/setup/profile", {"profile": "fresh", "limit": 3})
        self.assertEqual(status, 400)
        self.assertIn("state directory changed", json.loads(body)["error"])
        self.assertEqual(self.ws.conf.read_text(encoding="utf-8"), changed)
        data = json.loads(self.srv.request("GET", "/api/data")[1])
        self.assertEqual(data["setup"]["root"], str(self.ws.root))

    def test_state_directory_resolution_error_keeps_the_degraded_view(self) -> None:
        conf = self.ws.base / "no-state.toml"
        conf.write_text(toml_settings(f"root {self.ws.root}\nprofile team-a 2\n"), encoding="utf-8")
        srv = Server(self, self.ws, config=onboard.parse_config(conf), command_prefix=["fluffle"])
        broken = mock.Mock()
        broken.resolve.side_effect = RuntimeError("Symlink loop encountered")
        with mock.patch("fluffle.cli.user_state_dir", return_value=broken):
            status, body = srv.request("GET", "/api/data")
        self.assertEqual(status, 200, body)
        data = json.loads(body)
        self.assertIn("state directory cannot be resolved", data["settings_error"])
        self.assertIn("Symlink loop encountered", data["settings_error"])

    def test_explicit_state_record_for_the_default_folder_is_accepted(self) -> None:
        conf = self.ws.base / "defaulted.toml"
        conf.write_text(toml_settings(f"root {self.ws.root}\n"), encoding="utf-8")
        srv = Server(self, self.ws, config=onboard.parse_config(conf), command_prefix=["fluffle"])
        conf.write_text(toml_settings(f"root {self.ws.root}\nstate {self.ws.state_dir}\n"), encoding="utf-8")
        data = json.loads(srv.request("GET", "/api/data")[1])
        self.assertNotIn("settings_error", data)
        status, body = srv.post("/api/setup/profile", {"profile": "fresh", "limit": 3})
        self.assertEqual(status, 200, body)

    def test_explicit_state_record_for_another_folder_is_still_refused(self) -> None:
        conf = self.ws.base / "defaulted.toml"
        conf.write_text(toml_settings(f"root {self.ws.root}\n"), encoding="utf-8")
        srv = Server(self, self.ws, config=onboard.parse_config(conf), command_prefix=["fluffle"])
        conf.write_text(toml_settings(f"root {self.ws.root}\nstate {self.ws.base / 'other-state'}\n"), encoding="utf-8")
        data = json.loads(srv.request("GET", "/api/data")[1])
        self.assertIn("restart the dashboard", data["settings_error"])
        status, body = srv.post("/api/setup/profile", {"profile": "fresh", "limit": 3})
        self.assertEqual(status, 400)
        self.assertIn("state directory changed", json.loads(body)["error"])

    def test_setup_save_after_settings_appear_keeps_first_run_closed(self) -> None:
        missing = self.ws.base / "late.toml"
        srv = Server(self, self.ws, config=Config(missing, self.ws.base, {}, {}))
        onboard.create_config(missing, self.ws.root)
        status, body = srv.post("/api/setup/profile", {"profile": "fresh", "limit": 3})
        self.assertEqual(status, 200, body)
        missing.unlink()
        self.assertFalse(json.loads(srv.request("GET", "/api/data")[1])["setup"]["ready"])
        status, body = srv.post("/api/setup/profile", {"profile": "other", "limit": 3})
        self.assertEqual(status, 400)
        self.assertIn("The settings file is missing", json.loads(body)["error"])
        self.assertFalse(missing.exists())

    def test_root_save_refuses_a_context_record_added_during_the_save(self) -> None:
        conf = self.ws.base / "root-race.toml"
        settings = f"root {self.ws.root}\nstate {self.ws.state_dir}\n"
        conf.write_text(toml_settings(settings), encoding="utf-8")
        srv = Server(self, self.ws, config=onboard.parse_config(conf), command_prefix=["fluffle"], docker_context="ctx")
        real_ensure_config_root = onboard.ensure_config_root

        def concurrent_writer(config_file, root, **kwargs):
            # Another writer adds a context record after the pre-save check and before the root helper returns.
            config_file.write_text(toml_settings(settings + "context other\n"), encoding="utf-8")
            return real_ensure_config_root(config_file, root, **kwargs)

        with mock.patch.object(onboard, "ensure_config_root", side_effect=concurrent_writer):
            status, body = srv.post("/api/setup/root", {"root": str(self.ws.root)})
        self.assertEqual(status, 400)
        self.assertIn("the Docker context changed in the settings file", json.loads(body)["error"])
        with mock.patch.object(dashboard, "collect", wraps=dashboard.collect) as collect:
            data = json.loads(srv.request("GET", "/api/data")[1])
        self.assertIn("restart the dashboard", data["settings_error"])
        self.assertIsNone(collect.call_args.args[0].docker_context, "the previous snapshot is kept")
        self.assertEqual(collect.call_args.kwargs["docker_context"], "ctx")

    def test_first_run_creates_settings_after_an_explicit_root_selection(self) -> None:
        missing = self.ws.base / "new.toml"
        srv = Server(self, self.ws, config=Config(missing, self.ws.base, {}, {}))
        self.assertFalse(json.loads(srv.request("GET", "/api/data")[1])["setup"]["ready"])
        self.assertFalse(missing.exists())
        for root in ("relative/root", str(self.ws.base / "missing"), "folder\n"):
            with self.subTest(root=root):
                self.assertEqual(srv.post("/api/setup/root", {"root": root})[0], 400)
        self.assertFalse(missing.exists())
        status, body = srv.post("/api/setup/root", {"root": str(self.ws.root)})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["root"], str(self.ws.root.resolve()))
        setup = json.loads(srv.request("GET", "/api/data")[1])["setup"]
        self.assertEqual(setup, {"ready": True, "root": str(self.ws.root), "profiles": {}})
        self.assertEqual(srv.post("/api/setup/root", {"root": str(self.ws.base)})[0], 400)

    def test_first_run_loads_settings_created_by_another_command(self) -> None:
        missing = self.ws.base / "new.toml"
        srv = Server(self, self.ws, config=Config(missing, self.ws.base, {}, {}))
        onboard.create_config(missing, self.ws.root)
        status, body = srv.post("/api/setup/root", {"root": str(self.ws.base)})
        self.assertEqual(status, 400)
        self.assertIn(str(self.ws.root), json.loads(body)["error"])
        self.assertEqual(srv.post("/api/setup/root", {"root": str(self.ws.root)})[0], 200)
        self.assertEqual(json.loads(srv.request("GET", "/api/data")[1])["setup"]["root"], str(self.ws.root.resolve()))

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_dashboard_follows_a_repointed_settings_symlink(self) -> None:
        first = self.ws.base / "settings-first.toml"
        second = self.ws.base / "settings-second.toml"
        alias = self.ws.base / "settings.toml"
        first.write_text(
            toml_settings(f"root {self.ws.root}\nstate {self.ws.state_dir}\nprofile team-a 2\n"), encoding="utf-8"
        )
        second.write_text(
            toml_settings(f"root {self.ws.root}\nstate {self.ws.state_dir}\nprofile team-b 2\n"), encoding="utf-8"
        )
        alias.symlink_to(first)
        config = onboard.parse_config(alias)
        self.assertEqual(config.source_path, alias.absolute())
        srv = Server(self, self.ws, config=config, command_prefix=["fluffle"])
        alias.unlink()
        alias.symlink_to(second)
        # The setup write itself must resolve the active symlink target; no poll
        # is required to refresh the cached config first.
        status, body = srv.post("/api/setup/profile", {"profile": "fresh", "limit": 3})
        self.assertEqual(status, 200, body)
        self.assertIn("fresh", onboard.parse_config(second).profiles)
        self.assertNotIn("fresh", onboard.parse_config(first).profiles)

    def test_root_setup_is_refused_when_settings_disappear_after_start(self) -> None:
        conf = self.ws.base / "disappearing.toml"
        onboard.create_config(conf, self.ws.root)
        srv = Server(self, self.ws, config=Config(conf, self.ws.base, {}, {}))
        self.assertEqual(srv.request("GET", "/api/data")[0], 200)
        conf.unlink()
        status, body = srv.post("/api/setup/root", {"root": str(self.ws.base)})
        self.assertEqual(status, 400, body)
        self.assertIn("The settings file is missing", json.loads(body)["error"])
        self.assertFalse(conf.exists())
        self.assertFalse(json.loads(srv.request("GET", "/api/data")[1])["setup"]["ready"])

    def test_root_setup_does_not_recreate_settings_deleted_before_the_write(self) -> None:
        conf = self.ws.base / "vanishing-root.toml"
        onboard.create_config(conf, self.ws.root)
        srv = Server(self, self.ws, config=Config(conf, self.ws.base, {}, {}))
        self.assertEqual(srv.request("GET", "/api/data")[0], 200)
        real_helper = onboard.ensure_config_root

        def delete_then_write(config_file: Path, root: Path, **kwargs: object) -> Config:
            config_file.unlink()
            return real_helper(config_file, root, **kwargs)

        with mock.patch.object(onboard, "ensure_config_root", side_effect=delete_then_write):
            status, body = srv.post("/api/setup/root", {"root": str(self.ws.root)})
        self.assertEqual(status, 400, body)
        self.assertIn("The settings file is missing", json.loads(body)["error"])
        self.assertFalse(conf.exists())

    def test_first_run_root_setup_does_not_overwrite_settings_created_during_the_write(self) -> None:
        missing = self.ws.base / "appearing-root.toml"
        srv = Server(self, self.ws, config=Config(missing, self.ws.base, {}, {}))
        real_helper = onboard.ensure_config_root

        def create_then_write(config_file: Path, root: Path, **kwargs: object) -> Config:
            onboard.create_config(config_file, self.ws.root)
            return real_helper(config_file, root, **kwargs)

        with mock.patch.object(onboard, "ensure_config_root", side_effect=create_then_write):
            status, body = srv.post("/api/setup/root", {"root": str(self.ws.root)})
        self.assertEqual(status, 400, body)
        self.assertIn("already exists", json.loads(body)["error"])
        self.assertEqual(onboard.parse_config(missing).root.resolve(), self.ws.root.resolve())

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot end with spaces")
    def test_first_run_preserves_trailing_space_in_the_repository_root(self) -> None:
        root = self.ws.base / "repositories "
        root.mkdir()
        missing = self.ws.base / "spaced-root.toml"
        srv = Server(self, self.ws, config=Config(missing, self.ws.base, {}, {}))
        status, _ = srv.post("/api/setup/root", {"root": str(root)})
        self.assertEqual(status, 200)
        setup = json.loads(srv.request("GET", "/api/data")[1])["setup"]
        self.assertEqual(setup["root"], str(root.resolve()))

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot contain line breaks")
    def test_root_setup_rejects_a_symlink_resolved_to_a_newline_path(self) -> None:
        target = self.ws.base / "root\nwith-break"
        target.mkdir()
        alias = self.ws.base / "root-alias"
        alias.symlink_to(target, target_is_directory=True)
        missing = self.ws.base / "newline-symlink.toml"
        srv = Server(self, self.ws, config=Config(missing, self.ws.base, {}, {}))
        self.assertEqual(srv.post("/api/setup/root", {"root": str(alias)})[0], 400)
        self.assertFalse(missing.exists())

    def test_handler_loads_settings_that_appeared_before_it_started(self) -> None:
        conf = self.ws.base / "created-before-dashboard.toml"
        onboard.create_config(conf, self.ws.root)
        onboard.add_profile(conf, "fresh", 3)
        fallback = Config(conf, self.ws.base, {}, {})
        grouped = grouped_review.GroupedReviews(fallback, self.ws.state, "ctx", self.ws.base)
        srv = Server(self, self.ws, config=fallback, grouped=grouped, command_prefix=["fluffle"])
        setup = json.loads(srv.request("GET", "/api/data")[1])["setup"]
        self.assertEqual(setup["root"], str(self.ws.root.resolve()))
        self.assertIn("fresh", setup["profiles"])
        self.assertEqual(grouped.config.profiles["fresh"].limit, 3)

    def test_handler_starts_with_its_supplied_config_when_settings_turn_invalid(self) -> None:
        srv = None
        with mock.patch.object(dashboard, "parse_config", side_effect=ConfigError("invalid after startup")):
            srv = Server(self, self.ws, config=self.config, grouped=self.grouped, command_prefix=["fluffle"])
            data = json.loads(srv.request("GET", "/api/data")[1])
        self.assertIn("invalid after startup", data["settings_error"])
        self.assertIsNotNone(srv)

    def test_handler_skips_initial_config_read_when_settings_readiness_fails(self) -> None:
        with (
            mock.patch.object(dashboard, "_settings_file_ready", side_effect=ConfigError("not a regular file")),
            mock.patch.object(dashboard, "parse_config") as parse_config,
        ):
            dashboard.make_handler(self.config, self.ws.state, __import__("datetime").UTC, 8765)
        parse_config.assert_not_called()

    def test_login_command_is_shown_for_a_normal_profile(self) -> None:
        conf = self.ws.base / "normal-profile.toml"
        onboard.create_config(conf, self.ws.root)
        onboard.add_profile(conf, "team-a", 3)
        srv = Server(self, self.ws, config=Config(conf, self.ws.base, {}, {}), command_prefix=["fluffle"])
        setup = json.loads(srv.request("GET", "/api/data")[1])["setup"]
        self.assertEqual(setup["profiles"]["team-a"], "fluffle login -- team-a")

    def test_provider_setup_refuses_a_dash_prefixed_profile(self) -> None:
        for name in ("-team", "-h", "-1", "--"):
            with self.subTest(name=name):
                status, body = self.srv.post("/api/setup/profile", {"profile": name, "limit": 3})
                self.assertEqual(status, 400)
                self.assertIn("profile names cannot start with '-'", json.loads(body)["error"])
        self.assertNotIn("-team", self.ws.config().profiles)
        status, _ = self.srv.post("/api/setup/profile", {"profile": "_team", "limit": 3})
        self.assertEqual(status, 200)
        self.assertIn("_team", self.ws.config().profiles)

    def test_provider_setup_refuses_a_name_that_only_differs_by_case(self) -> None:
        status, body = self.srv.post("/api/setup/profile", {"profile": "TEAM-A", "limit": 3})
        self.assertEqual(status, 400)
        self.assertRegex(json.loads(body)["error"], "'TEAM-A' differs from 'team-a' only by case")
        self.assertNotIn("TEAM-A", self.ws.config().profiles)

    def test_provider_setup_refuses_reserved_evidence_name_before_writing(self) -> None:
        for name in ("evidence", "EVIDENCE"):
            with self.subTest(name=name):
                status, body = self.srv.post("/api/setup/profile", {"profile": name, "limit": 3})
                self.assertEqual(status, 400)
                self.assertIn("reserved for Fluffle state", json.loads(body)["error"])
                self.assertNotIn(name, self.ws.config().profiles)

    def test_settings_path_replaced_by_directory_keeps_last_valid_config(self) -> None:
        self.ws.conf.unlink()
        self.ws.conf.mkdir()
        data = json.loads(self.srv.request("GET", "/api/data")[1])
        self.assertIn("not a regular file", data["settings_error"])
        self.assertFalse(data["setup"]["ready"])
        self.assertEqual(self.grouped.config.root, self.config.root)

    def test_profile_and_mapping_are_live_and_stale_mapping_is_refused(self) -> None:
        checkout = self.ws.add_repo("projects/new checkout")
        self.assertEqual(self.srv.post("/api/setup/profile", {"profile": "team-c", "limit": 4})[0], 200)
        self.assertEqual(self.grouped.config.profiles["team-c"].limit, 4)
        data = json.loads(self.srv.request("GET", "/api/data")[1])
        self.assertEqual(data["setup"]["profiles"]["team-c"], "fluffle --docker-context ctx login -- team-c")
        self.assertEqual(
            self.srv.post(
                "/api/setup/mapping",
                {
                    "repo": str(checkout),
                    "profile": "team-c",
                    "canonical_path": str(checkout.resolve()),
                    "repository": "projects/new checkout",
                },
            )[0],
            200,
        )
        self.assertEqual(self.grouped.config.repos["projects/new checkout"].profile, "team-c")
        app = self.ws.root / "projects/app"
        mapping = {
            "repo": "projects/app",
            "profile": "team-c",
            "previous": "team-a",
            "canonical_path": str(app.resolve()),
            "repository": "projects/app",
        }
        self.assertEqual(self.srv.post("/api/setup/mapping", mapping)[0], 200)
        self.assertEqual(self.srv.post("/api/setup/mapping", {**mapping, "profile": "team-b"})[0], 400)
        self.assertEqual(self.ws.config().repos["projects/app"].profile, "team-c")

    @unittest.skipIf(
        os.name == "nt" or os.pathconf("/", "PC_PATH_MAX") < 4096, "long paths exceed this platform's path limit"
    )
    def test_long_mapping_payload_over_the_old_limit_is_saved_through_the_post_handler(self) -> None:
        relative = "projects/" + "/".join(["segment0000000000"] * 130)
        checkout = self.ws.add_repo(relative)
        payload = {
            "repo": relative,
            "profile": "team-b",
            "previous": None,
            "canonical_path": str(checkout.resolve()),
            "repository": relative,
        }
        self.assertGreater(len(json.dumps(payload).encode()), 4096)
        status, body = self.srv.post("/api/setup/mapping", payload)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.ws.config().repos[relative].profile, "team-b")

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_profile_write_rejects_settings_symlink_retargeted_before_writer_lock(self) -> None:
        first = self.ws.base / "settings-first.toml"
        second = self.ws.base / "settings-second.toml"
        alias = self.ws.conf
        original = alias.read_text(encoding="utf-8")
        first.write_text(original, encoding="utf-8")
        second.write_text(
            toml_settings(f"root {self.ws.root}\nstate {self.ws.state_dir}\nprofile team-a 2\nprofile team-b 2\n"),
            encoding="utf-8",
        )
        alias.unlink()
        alias.symlink_to(first)
        config = onboard.parse_config(alias)
        srv = Server(self, self.ws, config=config, command_prefix=["fluffle"])
        real_add_profile = onboard.add_profile

        def retarget_then_write(config_file: Path, profile: str, limit: int, **kwargs):
            alias.unlink()
            alias.symlink_to(second)
            return real_add_profile(config_file, profile, limit, **kwargs)

        with mock.patch.object(onboard, "add_profile", side_effect=retarget_then_write):
            status, body = srv.post("/api/setup/profile", {"profile": "team-c", "limit": 4})
        self.assertEqual(status, 400)
        self.assertIn("settings file changed", json.loads(body)["error"])
        self.assertEqual(first.read_text(encoding="utf-8"), original)
        self.assertNotIn("team-c", onboard.parse_config(second).profiles)

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_profile_write_rechecks_settings_symlink_before_atomic_publication(self) -> None:
        first = self.ws.base / "settings-first.toml"
        second = self.ws.base / "settings-second.toml"
        alias = self.ws.conf
        original = alias.read_text(encoding="utf-8")
        first.write_text(original, encoding="utf-8")
        second.write_text(
            toml_settings(f"root {self.ws.root}\nstate {self.ws.state_dir}\nprofile team-a 2\nprofile team-b 2\n"),
            encoding="utf-8",
        )
        alias.unlink()
        alias.symlink_to(first)
        config = onboard.parse_config(alias)
        srv = Server(self, self.ws, config=config, command_prefix=["fluffle"])
        real_write_atomic = onboard._write_atomic

        def retarget_before_publication(path: Path, text: str, **kwargs):
            if path == first:
                alias.unlink()
                alias.symlink_to(second)
            return real_write_atomic(path, text, **kwargs)

        with mock.patch.object(onboard, "_write_atomic", side_effect=retarget_before_publication):
            status, body = srv.post("/api/setup/profile", {"profile": "team-c", "limit": 4})
        self.assertEqual(status, 400)
        self.assertIn("settings file changed", json.loads(body)["error"])
        self.assertEqual(first.read_text(encoding="utf-8"), original)
        self.assertNotIn("team-c", onboard.parse_config(second).profiles)

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_mapping_write_rechecks_settings_symlink_before_atomic_publication(self) -> None:
        first = self.ws.base / "settings-first.toml"
        second = self.ws.base / "settings-second.toml"
        alias = self.ws.conf
        original = alias.read_text(encoding="utf-8")
        first.write_text(original, encoding="utf-8")
        second.write_text(original, encoding="utf-8")
        alias.unlink()
        alias.symlink_to(first)
        config = onboard.parse_config(alias)
        grouped = grouped_review.GroupedReviews(config, self.ws.state, "ctx", self.ws.base)
        srv = Server(self, self.ws, config=config, grouped=grouped, command_prefix=["fluffle"])
        real_write_atomic = onboard._write_atomic

        def retarget_before_publication(path: Path, text: str, **kwargs):
            if path == first:
                alias.unlink()
                alias.symlink_to(second)
            return real_write_atomic(path, text, **kwargs)

        with mock.patch.object(onboard, "_write_atomic", side_effect=retarget_before_publication):
            status, body = srv.post(
                "/api/setup/mapping",
                {
                    "repo": "projects/app",
                    "profile": "team-b",
                    "previous": "team-a",
                    "canonical_path": str((self.ws.root / "projects/app").resolve()),
                    "repository": "projects/app",
                },
            )
        self.assertEqual(status, 400)
        self.assertIn("settings file changed", json.loads(body)["error"])
        self.assertEqual(onboard.parse_config(first).repos["projects/app"].profile, "team-a")
        self.assertEqual(onboard.parse_config(second).repos["projects/app"].profile, "team-a")

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_profile_write_uses_the_settings_target_selected_before_it_becomes_a_symlink(self) -> None:
        first = self.ws.base / "settings-first.toml"
        second = self.ws.base / "settings-second.toml"
        alias = self.ws.conf
        original = alias.read_text(encoding="utf-8")
        first.write_text(original, encoding="utf-8")
        second.write_text(original, encoding="utf-8")
        alias.unlink()
        alias.symlink_to(first)
        config = onboard.parse_config(alias)
        srv = Server(self, self.ws, config=config, command_prefix=["fluffle"])
        real_write_atomic = onboard._write_atomic

        def replace_selected_target(path: Path, text: str, **kwargs):
            if path == first:
                first.unlink()
                first.symlink_to(second)
            return real_write_atomic(path, text, **kwargs)

        with mock.patch.object(onboard, "_write_atomic", side_effect=replace_selected_target):
            status, body = srv.post("/api/setup/profile", {"profile": "team-c", "limit": 4})
        self.assertEqual(status, 400)
        self.assertIn("settings file changed", json.loads(body)["error"])
        self.assertTrue(first.is_symlink())
        self.assertEqual(first.resolve(), second.resolve())
        self.assertNotIn("team-c", onboard.parse_config(second).profiles)

    def test_mapping_requires_the_checked_canonical_checkout(self) -> None:
        status, body = self.srv.post(
            "/api/setup/mapping", {"repo": "projects/app", "profile": "team-a", "previous": "team-a"}
        )
        self.assertEqual(status, 400)
        self.assertIn("Check the repository again", json.loads(body)["error"])

    def test_mapping_requires_the_checked_repository_key(self) -> None:
        app = self.ws.root / "projects/app"
        status, body = self.srv.post(
            "/api/setup/mapping",
            {
                "repo": "projects/app",
                "profile": "team-a",
                "previous": "team-a",
                "canonical_path": str(app.resolve()),
                "repository": None,
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("Check the repository again", json.loads(body)["error"])

    def test_mapping_save_uses_the_checked_repository_key_without_a_duplicate_field(self) -> None:
        checkout = self.ws.root / "projects/app"
        status, body = self.srv.post(
            "/api/setup/mapping",
            {
                "repo": "projects/app",
                "profile": "team-b",
                "previous": "team-a",
                "canonical_path": str(checkout.resolve()),
            },
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(self.ws.config().repos["projects/app"].profile, "team-b")
        status, body = self.srv.post(
            "/api/setup/mapping",
            {
                "repo": "projects/app ",
                "profile": "team-a",
                "previous": "team-b",
                "canonical_path": str(checkout.resolve()),
            },
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(self.ws.config().repos["projects/app"].profile, "team-a")

    def test_mapping_save_does_not_trim_a_non_padded_missing_path(self) -> None:
        status, body = self.srv.post(
            "/api/setup/mapping",
            {
                "repo": "projects/missing",
                "profile": "team-b",
                "previous": None,
                "canonical_path": str((self.ws.root / "projects/missing").resolve()),
                "repository": "projects/missing",
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("not a folder", json.loads(body)["error"])

    def test_repository_recheck_and_dashboard_refresh_read_external_mapping_changes(self) -> None:
        onboard.set_mapping(self.config.config_file, "projects/app", "team-b", "team-a")
        suggestion = json.loads(self.srv.request("GET", "/api/suggest?repo=projects%2Fapp")[1])
        self.assertEqual(suggestion["mapping"], "team-b")
        data = json.loads(self.srv.request("GET", "/api/data")[1])
        self.assertIn("projects/app", data["profiles"][1]["repos"])
        self.assertNotIn("projects/app", data["profiles"][0]["repos"])

    def test_repository_validation_returns_without_running_owner_lookup(self) -> None:
        with (
            mock.patch.object(onboard, "origin_slug", side_effect=AssertionError("owner lookup must be optional")),
            mock.patch.object(
                onboard, "cached_identity", side_effect=AssertionError("identity lookup must be optional")
            ),
        ):
            result = json.loads(self.srv.request("GET", "/api/suggest?repo=projects%2Fapp")[1])
        self.assertTrue(result["valid"])
        self.assertEqual(result["mapping"], "team-a")
        self.assertEqual(result["profile"], "team-a")

    def test_repository_check_preserves_an_explicit_relative_tilde_path(self) -> None:
        self.ws.add_repo("~/app")
        suggestion = json.loads(self.srv.request("GET", "/api/suggest?repo=.%2F%2F~%2Fapp")[1])
        self.assertTrue(suggestion["valid"])
        self.assertEqual(suggestion["repository"], "~/app")

    def test_repository_recheck_returns_json_when_settings_cannot_be_refreshed(self) -> None:
        with mock.patch.object(dashboard, "parse_config", side_effect=ConfigError("invalid current settings")):
            status, body = self.srv.request("GET", "/api/suggest?repo=projects%2Fapp")
        self.assertEqual(status, 500)
        self.assertIn("invalid current settings", json.loads(body)["error"])

    def test_dashboard_data_and_page_report_invalid_current_settings(self) -> None:
        for path in ("/", "/api/data"):
            with (
                self.subTest(path=path),
                mock.patch.object(dashboard, "parse_config", side_effect=ConfigError("invalid current settings")),
            ):
                status, body = self.srv.request("GET", path)
                if path == "/":
                    self.assertEqual(status, 200)
                    self.assertIn(b"invalid current settings", body)
                    self.assertIn(
                        b'$("setup-root-form").hidden = DATA.setup.ready || Boolean(DATA.settings_error);', body
                    )
                    self.assertIn(
                        b'$("setup-configured").hidden = !DATA.setup.ready || Boolean(DATA.settings_error);', body
                    )
                else:
                    self.assertEqual(status, 200)
                    degraded = json.loads(body)
                    self.assertIn("invalid current settings", degraded["settings_error"])
                    self.assertEqual(degraded["profiles"], [])

    def test_degraded_data_keeps_grouped_attempt_recovery_enabled(self) -> None:
        pool = mock.Mock()
        view = dashboard.HistoryView(page=1)
        with (
            mock.patch.object(dashboard, "collect", return_value={"requests": [], "profiles": []}) as collect,
        ):
            result = dashboard._degraded_data(self.config, self.ws.state, UTC, "ctx", pool, "invalid settings", view)
        collect.assert_called_once_with(
            self.config, self.ws.state, UTC, docker_context="ctx", recovery_pool=pool, view=view
        )
        self.assertIn("invalid settings", result["settings_error"])

    def test_dashboard_withholds_setup_when_settings_file_disappears_after_start(self) -> None:
        rid = "20261201T120000Z-15-15"
        self.ws.state.mark_running(
            rid,
            {
                "profile": "team-a",
                "repository": "projects/app",
                "branch": "main",
                "started_at_utc": utc_iso(),
                "pid": os.getpid(),
                "request_id": rid,
                "status": "waiting",
            },
        )
        self.config.config_file.unlink()
        data = json.loads(self.srv.request("GET", "/api/data")[1])
        self.assertFalse(data["setup"]["ready"])
        self.assertIn("The settings file is missing", data["settings_error"])
        self.assertEqual(data["profiles"], [])
        self.assertEqual(self.grouped.config.profiles, self.config.profiles)
        status, body = self.srv.post("/api/setup/root", {"root": str(self.ws.base)})
        self.assertEqual(status, 400)
        self.assertIn("The settings file is missing", json.loads(body)["error"])
        self.assertFalse(self.config.config_file.exists())
        status, body = self.srv.post("/api/setup/profile", {"profile": "fresh", "limit": 3})
        self.assertEqual(status, 400)
        self.assertFalse(self.config.config_file.exists())
        self.assertEqual(self.srv.request("GET", "/api/requests")[0], 200)
        status, body = self.srv.post(f"/api/stop/{rid}")
        self.assertEqual(status, 200, body)
        self.assertTrue(self.ws.state.cancel_requested(rid))

    def test_another_spelling_is_checked_and_saved_under_the_key_the_page_lists(self) -> None:
        for listed, typed in (("projects/app", "projects/APP"), ("projects/APP", "projects/app")):
            with self.subTest(listed=listed), mock.patch.object(onboard.os.path, "samefile", return_value=True):
                self.ws.write_settings(self.ws.lines.replace("repo projects/app team-a", f"repo {listed} team-a"))
                checked = json.loads(self.srv.request("GET", f"/api/suggest?{urlencode({'repo': typed})}")[1])
                self.assertEqual((checked["repository"], checked["mapping"]), (listed, "team-a"))
                self.assertIs(checked["same_checkout"], True)
                status, body = self.srv.post(
                    "/api/setup/mapping",
                    {
                        "repo": typed,
                        "profile": "team-b",
                        "previous": checked["mapping"],
                        "canonical_path": checked["canonical_path"],
                        "repository": checked["repository"],
                    },
                )
                self.assertEqual(status, 200, body)
                saved = {rel: row.profile for rel, row in self.ws.config().repos.items()}
                self.assertEqual(saved, {listed: "team-b"})

    @unittest.skipIf(os.name == "nt", "Windows symlink creation can require Developer Mode")
    def test_mapping_detects_a_checkout_alias_changed_after_inspection(self) -> None:
        self.ws.add_repo("projects/other")
        alias = self.ws.root / "projects/alias"
        alias.symlink_to(self.ws.root / "projects/app", target_is_directory=True)
        inspected = json.loads(self.srv.request("GET", "/api/suggest?repo=projects%2Falias")[1])
        self.assertIs(inspected["same_checkout"], False)  # a saved key that is now a link names another checkout
        alias.unlink()
        alias.symlink_to(self.ws.root / "projects/other", target_is_directory=True)
        status, body = self.srv.post(
            "/api/setup/mapping",
            {
                "repo": "projects/alias",
                "profile": "team-b",
                "previous": "team-a",
                "canonical_path": inspected["canonical_path"],
                "repository": inspected["repository"],
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("checkout changed", json.loads(body)["error"])

    def test_setup_requires_write_guards_and_valid_inputs(self) -> None:
        path = "/api/setup/profile"
        self.assertEqual(self.srv.post(path, {"profile": "team-c", "limit": 4}, host="foreign.example")[0], 403)
        self.assertEqual(self.srv.request("POST", path, body=b'{"profile":"team-c","limit":4}')[0], 403)
        for payload in ({}, {"profile": "team-c\0", "limit": 4}, {"profile": "team-c", "limit": False}):
            with self.subTest(payload=payload):
                self.assertEqual(self.srv.post(path, payload)[0], 400)
        self.assertEqual(self.srv.post("/api/setup/unknown")[0], 404)
        self.assertEqual(
            self.srv.post(
                "/api/setup/mapping",
                {
                    "repo": "projects/app",
                    "profile": "team-a",
                    "previous": 1,
                    "canonical_path": str(self.ws.root / "projects/app"),
                },
            )[0],
            400,
        )
        self.assertNotIn("team-c", self.ws.config().profiles)

    def test_setup_write_error_returns_actionable_message(self) -> None:
        with mock.patch.object(onboard, "add_profile", side_effect=PermissionError("private detail")):
            status, body = self.srv.post("/api/setup/profile", {"profile": "team-c", "limit": 4})
        self.assertEqual(status, 500)
        self.assertNotIn(b"private detail", body)

    def test_check_sign_in_uses_only_selected_profile_and_returns_no_provider_output(self) -> None:
        path = "/api/setup/status"
        for value in True, False:
            with (
                self.subTest(signed_in=value),
                mock.patch.object(
                    docker, "probe_status", return_value=(value, "Account: private provider data")
                ) as probe,
            ):
                status, body = self.srv.post(path, {"profile": "team-b"})
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body), {"signed_in": value})
                probe.assert_called_once_with("ctx", docker.IMAGE_TAG, self.ws.state.auth_home("team-b"))
        with mock.patch.object(docker, "probe_status", side_effect=docker.DockerError("private failure")):
            status, body = self.srv.post(path, {"profile": "team-b"})
        self.assertEqual(status, 503)
        self.assertNotIn(b"private failure", body)
        self.assertEqual(self.srv.post(path, {"profile": "missing"})[0], 400)

    def test_check_sign_in_reports_settings_reload_errors_separately(self) -> None:
        with mock.patch.object(dashboard, "parse_config", side_effect=ConfigError("invalid current settings")):
            status, body = self.srv.post("/api/setup/status", {"profile": "team-b"})
        self.assertEqual(status, 500)
        self.assertEqual(json.loads(body), {"error": "Could not read current settings: invalid current settings"})


class SuggestEndpointTests(unittest.TestCase):
    """What a typed repository path should use. The GitHub lookup is always replaced."""

    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.srv = Server(self, self.ws, command_prefix=["python3"])
        onboard._IDENTITY_CACHE.update({"at": 0.0, "value": None})

    def suggest(self, repo: str):
        import urllib.parse

        status, body = self.srv.request("GET", "/api/suggest?repo=" + urllib.parse.quote(repo))
        self.assertEqual(status, 200)
        return json.loads(body)

    def owner_suggestion(self, repo: str):
        import urllib.parse

        status, body = self.srv.request("GET", "/api/owner-suggest?repo=" + urllib.parse.quote(repo))
        self.assertEqual(status, 200)
        return json.loads(body)

    def test_owner_suggestion_refresh_errors_and_invalid_paths_are_reported(self) -> None:
        with mock.patch.object(dashboard, "parse_config", side_effect=ConfigError("bad settings")):
            status, body = self.srv.request("GET", "/api/owner-suggest?repo=projects%2Fapp")
        self.assertEqual(status, 500)
        self.assertIn("bad settings", json.loads(body)["error"])
        invalid = self.owner_suggestion("/etc")
        self.assertFalse(invalid["valid"])
        self.assertIsNone(invalid["profile"])

    def test_repository_suggestions_report_filesystem_permission_errors_as_json(self) -> None:
        with mock.patch.object(onboard, "resolve_repo", side_effect=PermissionError("private detail")):
            checked = self.suggest("projects/app")
            owner = self.owner_suggestion("projects/app")
        for result in (checked, owner):
            self.assertFalse(result["valid"])
            self.assertEqual(result["reason"], "Could not read this checkout.")
            self.assertNotIn("private detail", result["reason"])
        with mock.patch.object(
            onboard, "resolve_repo", side_effect=[ValueError("missing exact path"), PermissionError("private detail")]
        ):
            padded = self.suggest("projects/app ")
        self.assertFalse(padded["valid"])
        self.assertEqual(padded["reason"], "Could not read this checkout.")

    def test_owner_suggestion_prefers_a_mapping_added_after_checkout_inspection(self) -> None:
        checkout = self.ws.add_repo("projects/local-only")
        checked = self.suggest("projects/local-only")
        self.assertIsNone(checked["mapping"])
        status, body = self.srv.post(
            "/api/setup/mapping",
            {
                "repo": "projects/local-only",
                "profile": "team-b",
                "previous": None,
                "canonical_path": str(checkout.resolve()),
                "repository": "projects/local-only",
            },
        )
        self.assertEqual(status, 200, body)
        data = self.owner_suggestion("projects/local-only")
        self.assertTrue(data["valid"])
        self.assertEqual(data["mapping"], "team-b")
        self.assertEqual(data["profile"], "team-b")
        self.assertEqual(data["canonical_path"], str(checkout.resolve()))

    def test_mapped_repository_uses_its_profile(self) -> None:
        data = self.suggest("projects/app")
        self.assertEqual(
            data,
            {
                "repository": "projects/app",
                "root": str(self.ws.root.resolve()),
                "canonical_path": str((self.ws.root / "projects/app").resolve()),
                "same_checkout": True,
                "mapping_eligible": True,
                "request_eligible": True,
                "request_reason": "",
                "mapping_reason": "",
                "mapping": "team-a",
                "profile": "team-a",
                "reason": "Already mapped.",
                "valid": True,
            },
        )

    def test_root_checkout_is_valid_but_not_mappable(self) -> None:
        (self.ws.root / ".git").mkdir()
        data = self.suggest("")
        self.assertTrue(data["valid"])
        self.assertFalse(data["mapping_eligible"])
        self.assertIn("configured root", data["mapping_reason"])
        self.assertTrue(data["request_eligible"])

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot contain line breaks")
    def test_repository_under_line_break_root_is_not_eligible_for_saved_requests(self) -> None:
        root = self.ws.base / "line\nbreak-root"
        checkout = root / "projects/app"
        (checkout / ".git").mkdir(parents=True)
        self.ws.write_settings(
            f"root-json {json.dumps(str(root))}\nstate {self.ws.state_dir}\nprofile team-a 2\nprofile team-b 2\n"
        )
        data = self.suggest("projects/app")
        self.assertTrue(data["valid"])
        self.assertTrue(data["mapping_eligible"])
        self.assertFalse(data["request_eligible"])
        self.assertIn("cannot be represented", data["request_reason"])

    @unittest.skipIf(os.name == "nt", "Windows treats drive-prefixed names as rooted paths")
    def test_drive_prefixed_relative_checkout_is_not_mappable(self) -> None:
        self.ws.add_repo("C:app")
        data = self.suggest("C:app")
        self.assertTrue(data["valid"])
        self.assertFalse(data["mapping_eligible"])
        self.assertIn("cannot be stored in the settings file", data["mapping_reason"])

    def test_invalid_utf8_config_is_a_configuration_error(self) -> None:
        self.ws.conf.write_bytes(b"root \xff\n")
        with self.assertRaisesRegex(ConfigError, "cannot read"):
            dashboard.parse_config(self.ws.conf)

    @unittest.skipIf(os.name == "nt", "Windows paths treat backslashes as separators")
    def test_backslash_checkout_is_not_eligible_for_saved_requests(self) -> None:
        self.ws.add_repo(r"projects/team\app")
        data = self.suggest(r"projects/team\app")
        self.assertTrue(data["valid"])
        self.assertFalse(data["request_eligible"])
        self.assertIn("cannot be represented", data["request_reason"])

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot end with spaces")
    def test_repository_setup_checks_the_exact_padded_checkout(self) -> None:
        checkout = self.ws.add_repo("projects/app ")
        data = self.suggest("projects/app ")
        self.assertEqual(data["repository"], "projects/app ")
        self.assertEqual(data["canonical_path"], str(checkout.resolve()))
        self.assertFalse(data["mapping_eligible"])

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot end with spaces")
    def test_repository_suggest_trims_only_when_exact_checkout_is_missing(self) -> None:
        data = self.suggest("projects/app ")
        self.assertEqual(data["repository"], "projects/app")
        self.assertEqual(data["canonical_path"], str((self.ws.root / "projects/app").resolve()))
        self.assertTrue(data["mapping_eligible"])

    @unittest.skipIf(os.name == "nt", "Windows directory names cannot end with spaces")
    def test_repository_suggest_rejects_missing_exact_and_trimmed_paths(self) -> None:
        data = self.suggest("projects/missing ")
        self.assertFalse(data["valid"])
        self.assertIn("not a folder", data["reason"])

    def test_invalid_path_is_reported_not_suggested(self) -> None:
        data = self.suggest("/etc")
        self.assertFalse(data["valid"])
        self.assertIsNone(data["profile"])

    def test_nul_in_path_is_invalid(self) -> None:
        self.assertFalse(self.suggest("app\0")["valid"])

    def test_empty_text_is_checked_as_the_root(self) -> None:
        data = self.suggest("")
        self.assertFalse(data["valid"])

    def test_repository_without_a_github_origin(self) -> None:
        self.ws.add_repo("projects/local-only")
        with mock.patch.object(onboard, "origin_slug", return_value=None):
            data = self.owner_suggestion("projects/local-only")
        self.assertIsNone(data["profile"])
        self.assertIn("No GitHub origin", data["reason"])

    def test_repository_with_an_origin_on_another_host(self) -> None:
        repo = self.ws.add_repo("projects/elsewhere")
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
        url = "https://gitlab.com/team/app.git"
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", url], check=True, env=env)
        data = self.owner_suggestion("projects/elsewhere")
        self.assertIsNone(data["profile"])
        self.assertIn("The origin is on GitLab, owned by 'team'", data["reason"])
        self.assertIn("Choose a profile", data["reason"])

    def test_gh_not_signed_in(self) -> None:
        self.ws.add_repo("projects/new")
        with (
            mock.patch.object(onboard, "origin_slug", return_value=("alice", "new")),
            mock.patch.object(onboard, "cached_identity", side_effect=onboard.GhError("gh is not signed in")),
        ):
            data = self.owner_suggestion("projects/new")
        self.assertIsNone(data["profile"])
        self.assertIn("Choose a profile", data["reason"])

    def test_unrelated_owner(self) -> None:
        self.ws.add_repo("projects/new")
        with (
            mock.patch.object(onboard, "origin_slug", return_value=("stranger", "new")),
            mock.patch.object(onboard, "cached_identity", return_value=onboard.GhIdentity(login="alice")),
        ):
            data = self.owner_suggestion("projects/new")
        self.assertIsNone(data["profile"])
        self.assertIn("not your account", data["reason"])

    def test_matching_owner_with_an_existing_profile_is_selected(self) -> None:
        self.ws.add_repo("projects/new")
        with (
            mock.patch.object(onboard, "origin_slug", return_value=("team-a", "new")),
            mock.patch.object(onboard, "cached_identity", return_value=onboard.GhIdentity(login="team-a")),
        ):
            data = self.owner_suggestion("projects/new")
        self.assertEqual(data["profile"], "team-a")
        self.assertIn("your GitHub account", data["reason"])

    def test_matching_owner_without_a_profile_points_to_setup(self) -> None:
        self.ws.add_repo("projects/new")
        with (
            mock.patch.object(onboard, "origin_slug", return_value=("alice", "new")),
            mock.patch.object(onboard, "cached_identity", return_value=onboard.GhIdentity(login="alice")),
        ):
            data = self.owner_suggestion("projects/new")
        self.assertIsNone(data["profile"])
        self.assertIn("Provider setup", data["reason"])


class LogEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.srv = Server(self, self.ws, command_prefix=["python3"], docker_context="ctx")
        self.rid = "20261201T120000Z-21-21"

    def entry(self, **extra) -> None:
        info = {
            "profile": "team-a",
            "repository": "projects/app",
            "branch": "main",
            "started_at_utc": utc_iso(),
            "pid": os.getpid(),
            "request_id": self.rid,
        }
        info.update(extra)
        self.ws.state.mark_running(self.rid, info)

    def test_waiting_review_returns_409(self) -> None:
        self.entry(status="waiting")
        status, _body = self.srv.request("GET", f"/api/log/{self.rid}")
        self.assertEqual(status, 409)

    def test_running_review_without_a_file_reads_docker(self) -> None:
        self.entry()
        with mock.patch.object(docker, "container_logs", return_value=b"one\ntwo\nthree\n") as logs:
            status, body = self.srv.request("GET", f"/api/log/{self.rid}?offset=0")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["text"], "one\ntwo\nthree\n")
        logs.assert_called_once_with("ctx", f"fluffle-{self.rid}")

    def test_a_local_review_that_ends_while_its_log_is_asked_for_reads_the_kept_log(self) -> None:
        """Its live entry was read before it went away. No container has its name on any Docker."""
        self.entry(provider="pr-agent")
        with mock.patch.object(docker, "container_logs", side_effect=AssertionError("asked Docker")):
            status, body = self.srv.request("GET", f"/api/log/{self.rid}")
            self.assertEqual((status, json.loads(body)["status"]), (409, "starting"))
            self.ws.state.logs_dir().mkdir(parents=True, exist_ok=True)
            self.ws.state.retained_log(self.rid).write_bytes(b"kept\n")
            status, body = self.srv.request("GET", f"/api/log/{self.rid}")
        self.assertEqual((status, json.loads(body)), (200, {"text": "kept\n", "offset": 5, "done": True}))

    def test_running_review_without_output_yet_is_starting(self) -> None:
        self.entry()
        with mock.patch.object(docker, "container_logs", return_value=None):
            status, body = self.srv.request("GET", f"/api/log/{self.rid}")
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body)["status"], "starting")

    def test_live_log_moved_while_it_is_read_returns_the_kept_copy(self) -> None:
        self.ws.state.logs_dir().mkdir(parents=True, exist_ok=True)
        self.ws.state.retained_log(self.rid).write_bytes(b"moved\n")
        self.ws.state.running_dir().mkdir(parents=True, exist_ok=True)
        live = self.ws.state.running_log(self.rid)
        live.write_bytes(b"gone\n")
        real_span = dashboard._file_span

        def fail_on_live(path, offset):
            if path == live:
                raise OSError("moved to logs/")
            return real_span(path, offset)

        with mock.patch.object(dashboard, "_file_span", side_effect=fail_on_live):
            status, body = self.srv.request("GET", f"/api/log/{self.rid}?offset=0")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["text"], "moved\n")
        self.assertTrue(data["done"])

    def test_offset_past_the_end_starts_again(self) -> None:
        self.entry()
        self.ws.state.running_log(self.rid).write_bytes(b"abc\n")
        _status, body = self.srv.request("GET", f"/api/log/{self.rid}?offset=999")
        self.assertEqual(json.loads(body)["text"], "abc\n")

    def test_bad_offset_is_treated_as_zero(self) -> None:
        self.entry()
        self.ws.state.running_log(self.rid).write_bytes(b"abc\n")
        _status, body = self.srv.request("GET", f"/api/log/{self.rid}?offset=abc")
        self.assertEqual(json.loads(body)["text"], "abc\n")

    def test_long_output_is_cut_at_a_line_end(self) -> None:
        self.entry()
        self.ws.state.running_log(self.rid).write_bytes(b"line one\nline two\nline three\n")
        with mock.patch.object(dashboard, "MAX_LOG_CHUNK", 12):
            _status, body = self.srv.request("GET", f"/api/log/{self.rid}?offset=0")
        data = json.loads(body)
        self.assertEqual(data["text"], "line one\n")
        self.assertEqual(data["offset"], len("line one\n"))

    def test_log_file_that_cannot_be_read_keeps_polling(self) -> None:
        self.entry()
        log = self.ws.state.running_log(self.rid)
        log.write_text("x", encoding="utf-8")
        with mock.patch.object(dashboard, "_file_span", side_effect=OSError):
            status, body = self.srv.request("GET", f"/api/log/{self.rid}")
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body)["status"], "starting")

    def test_finished_review_returns_its_kept_log_and_says_done(self) -> None:
        self.ws.state.logs_dir().mkdir(parents=True, exist_ok=True)
        self.ws.state.retained_log(self.rid).write_bytes(b"final error\n")
        status, body = self.srv.request("GET", f"/api/log/{self.rid}?offset=0")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["text"], "final error\n")
        self.assertTrue(data["done"])

    def test_finished_review_whose_kept_log_cannot_be_read_is_not_found(self) -> None:
        self.ws.state.logs_dir().mkdir(parents=True, exist_ok=True)
        self.ws.state.retained_log(self.rid).write_text("x", encoding="utf-8")
        with mock.patch.object(dashboard, "_file_span", side_effect=OSError):
            status, _body = self.srv.request("GET", f"/api/log/{self.rid}")
        self.assertEqual(status, 404)

    def test_finished_review_is_not_done_until_every_chunk_is_read(self) -> None:
        self.ws.state.logs_dir().mkdir(parents=True, exist_ok=True)
        self.ws.state.retained_log(self.rid).write_bytes(b"line one\nline two\n")
        with mock.patch.object(dashboard, "MAX_LOG_CHUNK", 9):
            _status, body = self.srv.request("GET", f"/api/log/{self.rid}?offset=0")
        self.assertFalse(json.loads(body)["done"])
        with mock.patch.object(dashboard, "MAX_LOG_CHUNK", 9):
            _status, body = self.srv.request("GET", f"/api/log/{self.rid}?offset=9")
        data = json.loads(body)
        self.assertEqual(data["text"], "line two\n")
        self.assertEqual(data["offset"], len(b"line one\nline two\n"))
        self.assertTrue(data["done"])

    def test_malformed_id_is_not_found(self) -> None:
        status, _ = self.srv.request("GET", "/api/log/..%2Fetc")
        self.assertEqual(status, 404)


class ReportEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)
        self.srv = Server(self, self.ws, command_prefix=["python3"])

    def test_report_too_large_is_not_served(self) -> None:
        rid = "20261201T120000Z-31-31"
        report = self.ws.state.review_dir("team-a") / f"{rid}.txt"
        report.write_text("x" * 100, encoding="utf-8")
        self.ws.state.append_run(
            {
                "request_id": rid,
                "started_at_utc": utc_iso(),
                "profile": "team-a",
                "repository": "projects/app",
                "branch": "main",
                "output_path": report.relative_to(self.ws.state.root).as_posix(),
                "exit_code": "0",
                "result": "success",
            }
        )
        with mock.patch.object(dashboard, "MAX_REPORT_BYTES", 10):
            status, _ = self.srv.request("GET", f"/report/{rid}")
        self.assertEqual(status, 404)

    def test_report_for_a_run_without_a_report_file(self) -> None:
        rid = "20261201T120000Z-32-32"
        self.ws.state.append_run(
            {
                "request_id": rid,
                "started_at_utc": utc_iso(),
                "profile": "team-a",
                "repository": "projects/app",
                "branch": "main",
                "output_path": "data/team-a/gone.txt",
                "exit_code": "1",
                "result": "failure",
            }
        )
        status, _ = self.srv.request("GET", f"/report/{rid}")
        self.assertEqual(status, 404)


class SpawnTests(unittest.TestCase):
    def test_launch_logs_past_the_retention_window_are_removed_on_the_next_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(dashboard.subprocess, "Popen") as popen:
            popen.return_value.pid = 4243
            logs = Path(tmp) / "launches"
            logs.mkdir()
            stale = logs / "20200101T000000000000Z.log"
            fresh = logs / "20990101T000000000000Z.log"
            stale.write_text("old\n", encoding="utf-8")
            fresh.write_text("recent\n", encoding="utf-8")
            eight_days_ago = time.time() - 8 * 24 * 60 * 60
            os.utime(stale, (eight_days_ago, eight_days_ago))
            launch = dashboard.spawn(["review"], logs)
            self.addCleanup(dashboard._LAUNCHES.pop, launch, None)
            self.assertFalse(stale.exists())
            self.assertTrue(fresh.exists())
            self.assertTrue((logs / f"{launch}.log").exists())

    def test_a_stale_log_of_a_launch_this_server_tracks_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(dashboard.subprocess, "Popen") as popen:
            popen.return_value.pid = 4245
            logs = Path(tmp) / "launches"
            logs.mkdir()
            tracked = logs / "20200101T000000000000Z.log"
            tracked.write_text("still referenced\n", encoding="utf-8")
            eight_days_ago = time.time() - 8 * 24 * 60 * 60
            os.utime(tracked, (eight_days_ago, eight_days_ago))
            dashboard._LAUNCHES["tracked-launch"] = (tracked, mock.Mock())
            self.addCleanup(dashboard._LAUNCHES.pop, "tracked-launch", None)
            launch = dashboard.spawn(["review"], logs)
            self.addCleanup(dashboard._LAUNCHES.pop, launch, None)
            self.assertTrue(tracked.exists())

    def test_a_launch_log_that_cannot_be_removed_is_reported_and_the_launch_still_starts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(dashboard.subprocess, "Popen") as popen:
            popen.return_value.pid = 4244
            logs = Path(tmp) / "launches"
            logs.mkdir()
            stale = logs / "20200101T000000000000Z.log"
            stale.write_text("old\n", encoding="utf-8")
            eight_days_ago = time.time() - 8 * 24 * 60 * 60
            os.utime(stale, (eight_days_ago, eight_days_ago))
            with (
                mock.patch.object(Path, "unlink", side_effect=PermissionError("locked")),
                mock.patch("sys.stderr") as err,
            ):
                launch = dashboard.spawn(["review"], logs)
            self.addCleanup(dashboard._LAUNCHES.pop, launch, None)
            self.assertTrue(stale.exists())
            text = "".join(str(c.args[0]) for c in err.write.call_args_list if c.args)
            self.assertIn("could not remove old launch log", text)

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_the_launch_log_is_owner_only_from_the_moment_it_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(dashboard.subprocess, "Popen") as popen:
            popen.return_value.pid = 4242
            logs = Path(tmp) / "launches"
            launch = dashboard.spawn(["review"], logs)
            self.addCleanup(dashboard._LAUNCHES.pop, launch, None)
            self.assertEqual(popen.call_args.kwargs["env"][DASHBOARD_REQUEST_ID_ENV], launch)
            self.assertEqual((logs / f"{launch}.log").stat().st_mode & 0o777, 0o600)
            self.assertEqual(logs.stat().st_mode & 0o777, 0o700)

    def test_spawn_passes_exit_status_and_log_to_its_callback(self) -> None:
        ws = Workspace(self)
        reported = threading.Event()
        result = []

        def callback(status, path, pid):
            result.append((status, path.read_text(encoding="utf-8").strip(), pid))
            reported.set()

        launch_id = dashboard.spawn(
            [sys.executable, "-c", "print('startup error'); raise SystemExit(3)"],
            ws.state.root / "launches",
            on_exit=callback,
        )
        self.assertTrue(reported.wait(5))
        self.addCleanup(dashboard._LAUNCHES.pop, launch_id, None)
        self.assertEqual(result, [(3, "startup error", dashboard._LAUNCHES[launch_id][1].pid)])

    def test_spawn_releases_worker_only_after_handoff(self) -> None:
        ws = Workspace(self)
        handoff_file = ws.base / "handed-off"
        finished = threading.Event()
        results = []

        def handoff(pid):
            handoff_file.write_text(str(pid), encoding="utf-8")

        def on_exit(status, log, pid):
            results.append((status, log.read_text(encoding="utf-8").strip(), pid))
            finished.set()

        source = (
            "import pathlib, sys\n"
            "print(pathlib.Path(sys.argv[1]).read_text() if sys.stdin.read(1) == '1' else 'closed')"
        )
        launch_id = dashboard.spawn(
            [sys.executable, "-c", source, str(handoff_file)],
            ws.state.root / "launches",
            on_start=handoff,
            on_exit=on_exit,
        )
        self.addCleanup(dashboard._LAUNCHES.pop, launch_id, None)
        self.assertTrue(finished.wait(5))
        self.assertEqual(
            results, [(0, handoff_file.read_text(encoding="utf-8"), dashboard._LAUNCHES[launch_id][1].pid)]
        )

    def test_spawn_runs_the_command_detached_and_logs_its_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs = Path(tmp) / "launches"
            launch = dashboard.spawn([sys.executable, "-c", "print('spawned')"], logs)
            self.addCleanup(dashboard._LAUNCHES.pop, launch, None)
            _, proc = dashboard._LAUNCHES[launch]
            try:
                self.assertEqual(proc.wait(timeout=15), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            files = list(logs.glob("*.log"))
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].stem, launch)
            self.assertEqual(files[0].read_text(encoding="utf-8").strip(), "spawned")


class RenderTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_settings_error_status_tracks_the_active_dashboard_view(self) -> None:
        helper = dashboard._TEMPLATE.split("function syncSettingsErrors", 1)[1].split("const groupProfileSelection", 1)[
            0
        ]
        route = dashboard._TEMPLATE.split("function renderLocation() {", 1)[1].split("let navigationGeneration", 1)[0]
        self.assertIn("syncSettingsErrors(Boolean(saved));", route)
        self.assertIn(
            "syncSettingsErrors();",
            dashboard._TEMPLATE.split("function renderAll() {", 1)[1].split("function syncSettingsErrors", 1)[0],
        )
        harness = r"""
const assert = require("node:assert/strict");
const nodes = {"settings-error": {}, "request-settings-error": {}};
let DATA = {settings_error: "Settings are invalid."};
let location = {hash: "#group-panel"};
function $(id) { return nodes[id]; }
function savedLocation() { const parts = location.hash.split("/"); return parts[0] === "#request" ? parts : null; }
"""
        assertions = r"""
syncSettingsErrors();
assert.equal(nodes["settings-error"].hidden, false);
assert.equal(nodes["request-settings-error"].hidden, true);
location.hash = "#request/request-1";
syncSettingsErrors(Boolean(savedLocation()));
assert.equal(nodes["settings-error"].hidden, true, "overview status hides on a saved request hash change");
assert.equal(nodes["request-settings-error"].hidden, false, "request status appears on the saved request view");
location.hash = "#group-panel";
syncSettingsErrors(Boolean(savedLocation()));
assert.equal(nodes["settings-error"].hidden, false);
assert.equal(nodes["request-settings-error"].hidden, true);
DATA.settings_error = "";
syncSettingsErrors();
assert.equal(nodes["settings-error"].hidden, true);
assert.equal(nodes["request-settings-error"].hidden, true);
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "function syncSettingsErrors" + helper + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_initial_page_data_preserves_proto_profile(self) -> None:
        html = dashboard.render_html({"setup": {"profiles": {"__proto__": "fluffle login __proto__"}}}, served=True)
        expression = html.split("let DATA = ", 1)[1].split(";", 1)[0]
        result = subprocess.run(
            ["node", "-"],
            input=(
                f"const DATA = {expression};\n"
                'const assert = require("node:assert/strict");\n'
                "assert.equal(Object.keys(DATA.setup.profiles).length, 1);\n"
                'assert.equal(Object.prototype.hasOwnProperty.call(DATA.setup.profiles, "__proto__"), true);\n'
                'assert.equal(DATA.setup.profiles["__proto__"], "fluffle login __proto__");\n'
            ),
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_snapshot_is_private_even_when_it_replaces_a_permissive_file(self) -> None:
        import datetime

        ws = Workspace(self)
        previous = os.umask(0)
        self.addCleanup(os.umask, previous)
        target = ws.base / "fresh" / "state" / "dashboard.html"
        dashboard.write_snapshot(ws.config(), ws.state, datetime.UTC, target)
        self.assertEqual(target.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(target.parent.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        os.chmod(target, 0o644)
        dashboard.write_snapshot(ws.config(), ws.state, datetime.UTC, target)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_interleaved_snapshot_writes_use_distinct_temp_files(self) -> None:
        ws = Workspace(self)
        config = ws.config()
        target = ws.state.root / "dashboard.html"
        replace = os.replace
        staged = []

        def replace_snapshot(source: Path, destination: Path) -> None:
            self.assertEqual(destination, target)
            self.assertEqual(source.parent, target.parent)
            if os.name == "posix":
                self.assertEqual(source.stat().st_mode & 0o777, 0o600)
            staged.append(source)
            if len(staged) == 1:
                self.assertEqual(source.read_text(encoding="utf-8"), "first snapshot")
                dashboard.write_snapshot(config, ws.state, UTC, target)
                self.assertEqual(target.read_text(encoding="utf-8"), "second snapshot")
                self.assertEqual(source.read_text(encoding="utf-8"), "first snapshot")
            else:
                self.assertNotEqual(source, staged[0])
            replace(source, destination)

        with (
            mock.patch.object(dashboard, "render_html", side_effect=["first snapshot", "second snapshot"]),
            mock.patch.object(dashboard.os, "replace", side_effect=replace_snapshot),
        ):
            dashboard.write_snapshot(config, ws.state, UTC, target)

        self.assertEqual(len(staged), 2)
        self.assertEqual(target.read_text(encoding="utf-8"), "first snapshot")
        for source in staged:
            self.assertFalse(source.exists())

    def test_snapshot_write_failure_removes_only_its_temp_file(self) -> None:
        ws = Workspace(self)
        target = ws.state.root / "dashboard.html"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("previous snapshot", encoding="utf-8")
        other_temp = target.parent / ".dashboard.html.other.tmp"
        other_temp.write_text("another snapshot", encoding="utf-8")

        def fail_replace(source: Path, destination: Path) -> None:
            self.assertEqual(destination, target)
            self.assertEqual(source.parent, target.parent)
            self.assertTrue(source.is_file())
            raise OSError("replace failed")

        with mock.patch.object(dashboard.os, "replace", side_effect=fail_replace) as replace:
            with self.assertRaisesRegex(OSError, "replace failed"):
                dashboard.write_snapshot(ws.config(), ws.state, UTC, target)

        source, _ = replace.call_args.args
        self.assertFalse(source.exists())
        self.assertEqual(target.read_text(encoding="utf-8"), "previous snapshot")
        self.assertEqual(other_temp.read_text(encoding="utf-8"), "another snapshot")

    def test_snapshot_page_has_no_action_controls(self) -> None:
        ws = Workspace(self)
        import datetime

        path = dashboard.write_snapshot(ws.config(), ws.state, datetime.UTC, ws.base / "snap" / "dashboard.html")
        html = path.read_text(encoding="utf-8")
        self.assertIn("Snapshot", html)
        self.assertNotIn("__DATA__", html)

    def test_polling_rechecks_panel_ownership_after_each_body_read(self) -> None:
        html = dashboard.render_html({}, served=True, nonce="test-nonce")
        self.assertIn("const data = await res.json();\n    if (LOG !== current) return;", html)
        self.assertIn("const text = await res.text();\n        if (LOG !== panel) return;", html)
        self.assertIn('if (LOG === current) setLogStatus("Disconnected, retrying");', html)

    def test_dashboard_skips_periodic_refreshes_but_queues_post_action_refreshes(self) -> None:
        html = dashboard.render_html({}, served=True, nonce="test-nonce")
        self.assertIn("function refresh({afterAction = false} = {})", html)
        self.assertIn("let refreshActionWaiters = [];", html)
        self.assertIn("if (refreshInFlight) return refreshInFlight;", html)
        self.assertIn("while (refreshRequested) {", html)
        self.assertIn("setInterval(refresh, 4000);", html)
        self.assertIn(
            "const refreshed = await refresh({afterAction: true});\n    const handled = onSaved(refreshed, response);",
            html,
        )
        self.assertIn("await reportGroupActionError(err, showStatus);", html)
        self.assertIn("void refresh({afterAction: true});\n  // Wait for the runner to confirm admission", html)
        self.assertIn('setup.id = request.id + "-setup-reviewer";', html)
        self.assertIn("if (isCurrent()) status.textContent = err.message;", html)
        self.assertIn("if (!refreshed && handled !== false && isCurrent())", html)
        self.assertIn('if (action === "profile") pendingProfileSelection = body.profile;', html)
        self.assertIn('label + " saved. Waiting for the dashboard to refresh its settings."', html)
        self.assertIn('aria-label="Finished standalone runs"', html)
        self.assertIn('No runs match these filters." : "No finished reviews yet."', html)
        self.assertIn("if (target && !LOG) {", html)
        self.assertIn('{root: $("setup-root").value}', html)
        self.assertIn("function resetNewRequestDraft()", html)
        self.assertIn("This checkout path contains a line break", html)
        self.assertIn("newRequestPathError(repo, canonicalPath)", html)
        self.assertIn("const input = canonicalPath;", html)
        self.assertIn("exactCheckoutDraft = {input, canonicalPath, expectedRepository};", html)
        self.assertIn("expected_root: groupDraftRoot || undefined,", html)
        self.assertIn('if (action === "latest") {\n    const repo = button.dataset.checkout;', html)
        self.assertIn("if (draftAtStart !== groupDraftId || routeAtStart !== location.hash", html)
        self.assertIn("navigationAtStart !== navigationGeneration) return;", html)
        self.assertIn("setUpNewRequest(check.canonical_path, check.canonical_path, check.repository);", html)
        self.assertIn("canonical_path: check.canonical_path", html)
        self.assertIn("repo: check.input,", html)
        self.assertIn("repository: check.repository,", html)
        self.assertIn("mapping changed since it was checked", html)
        self.assertIn("function reconcileCheckedMapping(check, displayedMapping, saving, observation, root)", html)
        self.assertIn("function reconcileRepositoryObservation(data)", html)
        self.assertIn('$("new-request").hidden = !GROUPED_ACTIONS || Boolean(DATA.settings_error);', html)
        self.assertIn('id="start-check" hidden>Check checkout again</button>', html)
        self.assertIn("if (startRootNeedsCheck) void suggestProfile();", html)
        self.assertIn("const runsById = new Map(request.runs.map((run) => [run.id, run]));", html)
        self.assertIn("repoCheck.observedAt = DATA.settings_observation || settingsObservation;", html)
        self.assertIn("const pendingLatestChecks = new Set();", html)
        self.assertIn("latest.disabled = pendingLatestChecks.has(request.id) || Boolean(DATA.settings_error);", html)
        self.assertIn("current.disabled = Boolean(DATA.settings_error);", html)
        self.assertIn("repository: check.repository,", html)
        self.assertIn('id="request-settings-error"', html)
        self.assertIn("if (err.savedRequestId)", html)
        self.assertIn("const currentMapping = DATA.profiles.find", html)
        self.assertIn('const inspectionPath = repo.startsWith("~") ? "./" + repo : repo;', html)
        self.assertIn("pendingLatestChecks.add(group);", html)
        self.assertIn("pendingLatestChecks.delete(group);", html)
        self.assertIn("Waiting for the original report to appear.", html)
        self.assertIn("body.fallback_profile = fallbackProfile.profile;", html)
        self.assertIn("body.fallback_checkout = fallbackProfile.canonicalPath;", html)
        self.assertIn('b.dataset.repo = r.repository.startsWith("~") ? "./" + r.repository : r.repository;', html)
        self.assertIn("await refresh({afterAction: true});\n    } else if (draftId === groupDraftId)", html)
        self.assertIn("error.savedRequestId = data.saved ? data.request_id : null;", html)
        self.assertIn('"It was saved, but "', html)
        self.assertIn('"its review worker could not launch: "', html)
        self.assertIn("Earlier draft was saved, but", html)
        self.assertIn("Open earlier saved request ", html)
        self.assertIn("runs.filter(isOutstanding).map((run) => JSON.stringify([run.provider, run.profile]))", html)
        self.assertIn('list.append(new Option(r, r.startsWith("~") ? "./" + r : r));', html)
        self.assertIn("const input = canonicalPath;", html)
        self.assertIn("reconcileRepositoryObservation(data);", html)
        self.assertNotIn("data = reconcileRepositoryObservation(data);", html)
        self.assertIn('autoProfileSource === "mapping"', html)
        self.assertIn("run.result?.report_inline", html)
        self.assertIn("if (SERVED && r.report_inline)", html)
        self.assertIn("Too large to display here.", html)
        self.assertIn('if ($("setup-profile-name").value === draft)', html)
        self.assertIn("const timedOut = new Promise((resolve, reject)", html)
        self.assertIn("controller.abort();", html)
        self.assertIn("await Promise.race([response, timedOut]);", html)
        self.assertIn('"./" + exactCheckoutDraft.expectedRepository', html)
        self.assertIn('exactCheckoutDraft.expectedRepository.startsWith("~")', html)
        self.assertIn('const repo = $("setup-repo").value;', html)
        self.assertIn('$("setup-map-profile").disabled = !repoCheck?.mapping_eligible || !!repoCheck?.stale;', html)
        self.assertIn("const responseBody = (async () => {", html)
        self.assertIn("await Promise.race([responseBody, timedOut]);", html)
        self.assertIn("let groupDraftId = 0;", html)
        self.assertIn("if (draftId === groupDraftId) {", html)
        self.assertIn('$("group-form").addEventListener("input", invalidateGroupDraft);', html)
        self.assertIn('$("group-form").addEventListener("change", invalidateGroupDraft);', html)
        self.assertIn('$("group-repo").addEventListener("input", () => { exactCheckoutDraft = null; });', html)
        self.assertIn("repoCheck.canonical_path, repoCheck.canonical_path, repoCheck.repository", html)
        self.assertIn('const exact = exactCheckoutDraft?.input === $("group-repo").value;', html)
        self.assertIn("expected_checkout: exact ? exactCheckoutDraft.canonicalPath : undefined,", html)
        self.assertIn(
            "const expected = fallbackProfile?.input === repo ? fallbackProfile : fallbackProfile === true",
            html,
        )
        self.assertIn("settingsConfirmed = !DATA.settings_error;", html)
        self.assertIn("repoCheck?.request_eligible === false", html)
        self.assertIn(
            'return [...$("group-profiles").querySelectorAll("input:checked")].map((input) => input.value);', html
        )
        self.assertIn('$("setup-auth-profile").value = pendingProfileSelection;', html)
        self.assertIn("if (displayed !== profile) repoCheck.stale = true;", html)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_mapping_check_stays_stable_across_refresh_and_acknowledges_save(self) -> None:
        code = dashboard._TEMPLATE.split("function reconcileCheckedMapping", 1)[1].split("function renderSetup", 1)[0]
        save_code = dashboard._TEMPLATE.split("async function saveSetup", 1)[1].split('$("setup-root-form")', 1)[0]
        assertions = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "save assertions did not complete"));
let settingsRefreshGeneration = 4;
let currentRoot = "/repos-a";
const checked = {
  repository: "projects/demo", mapping: "team-a", profile: "team-a",
  mapping_eligible: true, observedAt: 0, generation: 4, root: currentRoot,
};
assert.strictEqual(reconcileCheckedMapping(checked, "team-b", false, 1, currentRoot), checked);
assert.equal(checked.mapping, "team-a", "a poll must not replace the checked mapping");
assert.equal(checked.stale, true, "an outside mapping change requires a fresh check");
const observed = {repository: "projects/demo", mapping: "team-b", stale: false, observedAt: 8, root: currentRoot};
observed.generation = 4;
reconcileCheckedMapping(observed, "team-a", false, 7, currentRoot);
assert.equal(observed.stale, false, "a poll started before the repository check is ignored");
settingsRefreshGeneration = 5;
reconcileCheckedMapping(observed, "team-b", false, 8, currentRoot);
assert.equal(observed.stale, false, "an overlapping poll that agrees keeps the check usable");
const overlapConflict = {mapping: "team-a", stale: false, observedAt: 8, generation: 4, root: currentRoot};
reconcileCheckedMapping(overlapConflict, "team-b", false, 8, currentRoot);
assert.equal(overlapConflict.stale, true, "an overlapping poll that conflicts requires a recheck");
settingsRefreshGeneration = 5;
reconcileCheckedMapping(observed, "team-b", false, 9, currentRoot);
assert.equal(observed.stale, false, "a later poll can confirm the checked mapping");
reconcileCheckedMapping(observed, "team-c", false, 10, currentRoot);
assert.equal(observed.stale, true, "a later external mapping change requires a recheck");
const rootCheck = {mapping: null, stale: false, observedAt: 10, root: "/repos-a"};
reconcileCheckedMapping(rootCheck, null, false, 11, "/repos-b");
assert.equal(rootCheck.stale, true, "a check from the previous root is invalidated even when mappings are both empty");
assert.equal(rootCheck.rootStale, true);
reconcileCheckedMapping(rootCheck, null, false, 12, "/repos-a");
assert.equal(rootCheck.stale, true, "a root change stays invalid until a fresh repository check succeeds");
assert.equal(acknowledgeCheckedMapping(checked, "team-c").mapping, "team-c");
assert.equal(acknowledgeCheckedMapping(checked, "team-c").stale, false);
const changedRootSave = acknowledgeCheckedMapping({...checked, root: "/repos-a"}, "team-c", "/repos-b");
assert.equal(changedRootSave.stale, true, "a save cannot confirm a checkout checked under another root");
assert.equal(changedRootSave.rootStale, true, "a changed root requires a fresh repository check");
const saving = {mapping: "team-a", stale: false, observedAt: 0, root: currentRoot};
reconcileCheckedMapping(saving, "team-c", true, 1, currentRoot);
assert.equal(saving.stale, false, "the save's own refresh must not invalidate its check");
const saved = acknowledgeCheckedMapping(saving, "team-c");
assert.equal(saved.profile, "team-c");
assert.equal(saved.stale, false, "the successful save is acknowledged");
let repoCheck = {repository: "projects/b"};
const earlierCheck = {repository: "projects/a"};
const actionMessage = {textContent: ""};
let current = {mapping: "team-a", stale: false};
let currentCheck = current;
const form = {querySelector: () => ({disabled: false})};
const status = {textContent: ""};
const event = {preventDefault() {}, currentTarget: form};
const $ = (id) => id === "action-msg" ? actionMessage : ({dataset: {saving: "true"}});
assert.equal(reportStaleMappingSave(earlierCheck), true);
assert.equal(actionMessage.textContent, "Mapping saved for projects/a; the current repository check is unchanged.");
function updateMappingControls() {}
async function api() { return {}; }
let refreshResult = true;
async function refresh() {
  current = reconcileCheckedMapping(current, "team-c", true);
  return refreshResult;
}
saveSetup(event, "mapping", {}, status, () => {
  current = acknowledgeCheckedMapping(current, "team-c");
  status.textContent = "Saved mapping for projects/demo.";
}, () => current === currentCheck).then(async () => {
  assert.equal(current.mapping, "team-c");
  assert.equal(current.stale, false);
  assert.equal(status.textContent, "Saved mapping for projects/demo.");
  refreshResult = false;
  actionMessage.textContent = "";
  let resolveStaleApi;
  api = () => new Promise((resolve) => { resolveStaleApi = resolve; });
  const pendingStaleSave = saveSetup(
    event, "mapping", {}, status, () => reportStaleMappingSave(earlierCheck), () => false
  );
  status.textContent = "Checkout B status";
  resolveStaleApi({});
  await pendingStaleSave;
  assert.equal(status.textContent, "Checkout B status", "a stale save leaves checkout B's status unchanged");
  assert.equal(actionMessage.textContent, "Mapping saved for projects/a; the current repository check is unchanged.",
    "the stale save writes its own notification");
  completed = true;
}).catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input="function reconcileCheckedMapping" + code + "async function saveSetup" + save_code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_rerun_of_a_history_key_confirms_the_resolved_checkout_before_starting(self) -> None:
        rerun_code = dashboard._TEMPLATE.split("async function rerunReview(", 1)[1].split(
            '$("runs").addEventListener', 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "rerun assertions did not complete"));
const DATA = {setup: {root: "/root-b"}};
let messages = [], started = [], confirmations = [], confirmAnswer = false, nextCheck = null;
function act(text) { messages.push(text); }
function startReview(...args) { started.push(args); }
const window = {confirm(text) { confirmations.push(text); return confirmAnswer; }};
globalThis.fetch = async (url) => {
  assert.equal(url, "/api/suggest?repo=projects%2Fapp");
  return {ok: true, json: async () => nextCheck};
};
"""
        assertions = r"""
(async () => {
  nextCheck = {valid: false, reason: "not a folder: /root-b/projects/app"};
  await rerunReview("projects/app", undefined);
  assert.deepEqual(started, [], "an unresolved key starts nothing");
  assert.equal(confirmations.length, 0);
  assert.match(messages[messages.length - 1], /Not started: not a folder/);

  nextCheck = {valid: true, root: "/root-a", canonical_path: "/root-a/projects/app", reason: ""};
  await rerunReview("projects/app", "team-a");
  assert.deepEqual(started, [], "a checkout resolved under another root is refused before launch");
  assert.equal(confirmations.length, 0);
  assert.match(messages[messages.length - 1], /Repository root changed/);

  nextCheck = {valid: true, root: "/root-b", canonical_path: "/root-b/projects/app", reason: ""};
  confirmAnswer = false;
  await rerunReview("projects/app", "team-a");
  assert.equal(confirmations.length, 1, "the resolved checkout is shown for confirmation");
  assert.match(confirmations[0], /\/root-b\/projects\/app/);
  assert.deepEqual(started, [], "declining the confirmation starts no review");
  assert.equal(messages[messages.length - 1], "Not started.");

  confirmAnswer = true;
  await rerunReview("projects/app", "team-a");
  assert.deepEqual(started, [["projects/app", "team-a",
    {input: "projects/app", canonicalPath: "/root-b/projects/app"}, true, []]],
    "accepting starts only the confirmed checkout");
  assert.match(confirmations[1], /saved review scope/);
  await rerunReview("projects/app", "team-a", [], false);
  assert.match(confirmations[2], /default scope \(no saved scope was recorded\)/);
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "async function rerunReview(" + rerun_code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_setup_save_has_a_bounded_request_with_the_action_header(self) -> None:
        html = dashboard._TEMPLATE
        self.assertIn(
            'headers: { "X-Fluffle": "1", "X-Fluffle-Token": "__TOKEN__", "Content-Type": "application/json" },',
            html,
        )
        self.assertIn("    signal,\n", html)
        self.assertIn('response = await api("/api/setup/" + action, body, controller.signal);', html)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_stalled_setup_save_reports_unconfirmed_refreshes_and_reenables_submit(self) -> None:
        save_code = dashboard._TEMPLATE.split("async function saveSetup(", 1)[1].split(
            '$("setup-root-form").addEventListener', 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "timeout assertions did not complete"));
let timeoutCallback = null, timeoutDelay = null;
globalThis.setTimeout = (callback, delay) => { timeoutCallback = callback; timeoutDelay = delay; return 1; };
globalThis.clearTimeout = () => { timeoutCallback = null; };
let apiSignal = null, refreshCalls = [], savedCalls = 0;
function updateMappingControls() {}
function api(_path, _body, signal) {
  apiSignal = signal;
  return new Promise((_resolve, reject) => {
    signal.addEventListener("abort", () => reject(Object.assign(new Error("aborted"), {name: "AbortError"})));
  });
}
async function refresh(options) { refreshCalls.push(options); return true; }
const submit = {disabled: false};
const event = {preventDefault() {}, currentTarget: {querySelector: () => submit}};
const status = {textContent: ""};
"""
        assertions = r"""
(async () => {
  const pending = saveSetup(event, "profile", {profile: "team-a"}, status, () => { savedCalls += 1; return true; });
  assert.equal(submit.disabled, true, "the submit button is locked while the save is in flight");
  assert.equal(timeoutDelay, 15000, "the save is bounded by a named timeout");
  timeoutCallback();
  await pending;
  assert.equal(apiSignal.aborted, true, "the stalled request is aborted");
  assert.equal(submit.disabled, false, "the submit button is re-enabled after the timeout");
  assert.equal(status.textContent,
    "The save could not be confirmed. Check the settings below before you try again.");
  assert.deepEqual(refreshCalls, [{afterAction: true}], "settings are refreshed to show the real state");
  assert.equal(savedCalls, 0, "a timed-out save is not reported as saved");
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "async function saveSetup(" + save_code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_root_setup_does_not_advance_when_saved_settings_are_not_current(self) -> None:
        save_code = dashboard._TEMPLATE.split("async function saveSetup(", 1)[1].split(
            '$("setup-root-form").addEventListener("submit",', 1
        )[0]
        root_listener = dashboard._TEMPLATE.split('$("setup-root-form").addEventListener("submit",', 1)[1].split(
            '$("setup-profile-form").addEventListener', 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "root setup assertions did not complete"));
const elements = {
  "setup-root-form": {addEventListener(_name, handler) { this.submit = handler; }},
  "setup-root": {value: "/repos", focus() { this.focused = true; }},
  "setup-root-status": {textContent: ""},
  "setup-profile-status": {textContent: ""},
  "setup-profile-name": {focus() { this.focused = true; }},
};
const submit = {disabled: false};
const $ = (id) => elements[id];
const DATA = {setup: {ready: true, root: "/repos"}};
function updateMappingControls() {}
async function api() { return {root: "/repos"}; }
let refreshedSetup = {ready: false, root: "/settings-dir"};
async function refresh() { DATA.setup = refreshedSetup; return true; }
const event = {preventDefault() {}, currentTarget: {querySelector() { return submit; }}};
"""
        assertions = r"""
(async () => {
  const scenarios = [{ready: false, root: "/settings-dir"}, {ready: true, root: "/repos-b"}];
  for (const setup of scenarios) {
    refreshedSetup = setup;
    delete elements["setup-root"].focused;
    delete elements["setup-profile-name"].focused;
    elements["setup-root-status"].textContent = "";
    elements["setup-profile-status"].textContent = "";
    await elements["setup-root-form"].submit(event);
    if (setup.ready) {
      // The root form is hidden once settings are ready, so the conflict is announced in a visible status
      // and focus moves to a visible control instead of the hidden root input.
      assert.match(elements["setup-profile-status"].textContent, /no longer current/, JSON.stringify(setup));
      assert.equal(elements["setup-profile-name"].focused, true, "focus moves to the visible profile field");
      assert.equal(elements["setup-root"].focused, undefined, "focus does not land on the hidden root input");
    } else {
      assert.match(elements["setup-root-status"].textContent, /no longer current/, JSON.stringify(setup));
      assert.equal(elements["setup-root"].focused, true, "the operator returns to root selection");
      assert.equal(elements["setup-profile-name"].focused, undefined, "setup does not advance to profile selection");
    }
    assert.equal(elements["setup-root-status"].textContent.includes("Saving"), false);
    assert.equal(submit.disabled, false);
  }
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness
            + "async function saveSetup("
            + save_code
            + '$("setup-root-form").addEventListener("submit",'
            + root_listener
            + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_navigation_generation_rejects_a_return_to_the_same_request(self) -> None:
        navigation = dashboard._TEMPLATE.split("let navigationGeneration = 0;", 1)[1].split(
            "function openSavedRequest", 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
const location = {hash: "#request/a"};
"""
        assertions = r"""
const started = navigationGeneration;
location.hash = "#group-panel";
noteNavigation();
location.hash = "#request/a";
noteNavigation();
assert.notEqual(navigationGeneration, started, "leaving and reopening the same URL is a new visit");
const returned = navigationGeneration;
noteNavigation();
assert.equal(navigationGeneration, returned, "polling without navigation keeps the generation");
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "let navigationGeneration = 0;" + navigation + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_repository_check_requests_recheck_when_overlapping_reads_disagree(self) -> None:
        helper = dashboard._TEMPLATE.split("function reconcileRepositoryObservation", 1)[1].split(
            "function reconcileCheckedMapping", 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
const DATA = {
  settings_observation: 8,
  setup: {root: "/repos"},
  profiles: [{name: "team-b", repos: ["projects/app"]}],
};
let settingsRefreshGeneration = 0;
let settingsObservation = 8;
"""
        assertions = r"""
const data = reconcileRepositoryObservation({
  request_observation: 8, repository: "projects/app", mapping: null, profile: "team-a",
});
assert.equal(data.observedAt, 8);
assert.equal(data.mapping, null, "an uncertain newer observation must not replace the checked value");
assert.equal(data.profile, "team-a");
assert.equal(data.stale, true);
assert.match(data.reason, /Check it again/);
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "function reconcileRepositoryObservation" + helper + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_automatic_reviewer_tracks_mapping_changes_but_manual_choice_stays(self) -> None:
        code = dashboard._TEMPLATE.split("function fillRepos()", 1)[1].split('\n$("start-btn").addEventListener', 1)[0]
        harness = r"""
const assert = require("node:assert/strict");
function Option(text, value) { return {text, value}; }
const elements = {
  "repo-options": {replaceChildren(...items) { this.items = items; }, append(item) { this.items.push(item); }},
  "start-profile": (() => {
    const select = {
      options: [], _value: "",
      replaceChildren(...items) { this.options = items; this.value = items[0]?.value || ""; },
      add(item) { this.options.push(item); }};
    Object.defineProperty(select, "value", {get() { return this._value; }, set(value) {
      this._value = this.options.some((option) => option.value === value) ? value : "";
    }});
    return select;
  })(),
  "start-repo": {value: "projects/app"},
  "start-panel": {hidden: true},
  "start-btn": {disabled: false},
  "start-check": {hidden: true, addEventListener() {}},
};
const $ = (id) => elements[id];
const DATA = {
  setup: {root: "/repos-a"},
  profiles: [{name: "team-a", repos: []}, {name: "team-b", repos: ["projects/app", "~/app"]}],
};
const SERVED = true;
let autoProfile = "team-a";
let autoProfileSource = "mapping";
let checkedRepository = {input: "/repos/projects/app", key: "projects/app"};
let ownerSuggestion = null;
let explicitProfile = null;
let lastStartRoot = "/repos-a";
let suggestGeneration = 0;
let startRootNeedsCheck = false;
let checkoutMessage = "";
function actCheckout(text) { checkoutMessage = text; }
function updateStartButton() {}
"""
        assertions = r"""
fillRepos();
assert.equal(elements["start-profile"].value, "team-b");
assert.deepEqual(elements["repo-options"].items.find((option) => option.text === "~/app"),
  {text: "~/app", value: "./~/app"}, "literal tilde repositories have an unambiguous selectable value");
elements["start-profile"].value = "team-a";
autoProfile = "team-a";
explicitProfile = "team-a";
fillRepos();
assert.equal(elements["start-profile"].value, "team-a", "an explicit reviewer remains an override");
DATA.profiles = [{name: "team-b", repos: ["projects/app"]}];
fillRepos();
assert.equal(elements["start-profile"].value, "", "an unavailable explicit profile is not selected");
DATA.profiles = [{name: "team-a", repos: []}, {name: "team-b", repos: ["projects/app"]}];
explicitProfile = null;
autoProfileSource = "mapping";
autoProfile = "team-b";
elements["start-repo"].value = "/repos/projects/app";
fillRepos();
assert.equal(elements["start-profile"].value, "team-b",
  "an absolute checked path keeps its canonical mapped reviewer on refresh");
checkedRepository = null;
fillRepos();
assert.equal(elements["start-profile"].value, "", "an unchecked absolute path does not match a relative config key");
elements["start-repo"].value = "projects/app";
explicitProfile = "team-a";
fillRepos();
assert.equal(elements["start-profile"].value, "team-a", "an explicit profile is restored when it returns");
explicitProfile = null;
ownerSuggestion = {input: "/repos/unmapped/app", profile: "team-a"};
checkedRepository = {input: "/repos/unmapped/app", key: "unmapped/app"};
elements["start-repo"].value = "/repos/unmapped/app";
autoProfile = "team-a";
autoProfileSource = "suggestion";
DATA.profiles = [{name: "team-a", repos: []}, {name: "team-b", repos: ["unmapped/app"]}];
fillRepos();
assert.equal(elements["start-profile"].value, "team-b", "a current mapping takes priority over an owner suggestion");
DATA.profiles = [{name: "team-a", repos: []}, {name: "team-b", repos: []}];
fillRepos();
assert.equal(elements["start-profile"].value, "team-a", "the owner suggestion returns when the mapping disappears");
checkedRepository = {input: "projects/app", key: "projects/app", canonicalPath: "/repos-a/projects/app"};
ownerSuggestion = {input: "projects/app", profile: "team-a"};
autoProfile = "team-a";
autoProfileSource = "suggestion";
elements["start-repo"].value = "projects/app";
checkedRepository = null; // The user edited the path immediately before the root refresh.
DATA.setup.root = "/repos-b";
fillRepos();
assert.equal(checkedRepository, null, "a root change invalidates the prior checkout inspection");
assert.equal(ownerSuggestion, null, "a root change invalidates the old owner suggestion");
assert.equal(startRootNeedsCheck, true, "a root change keeps Start blocked until a fresh checkout check");
assert.equal(elements["start-btn"].disabled, true);
assert.equal(elements["start-check"].hidden, false, "a root change exposes a way to recheck the checkout");
assert.match(checkoutMessage, /Check the checkout again/);
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "function fillRepos()" + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_report_reader_reopened_before_poll_keeps_its_single_registration(self) -> None:
        code = dashboard._TEMPLATE.split("const reportReaders = new Map();", 1)[1].split("function savedLocation()", 1)[
            0
        ]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "report reopen assertions did not complete"));
function node(tag, className = "", textContent = "") {
  return {tag, className, textContent, children: [], listeners: {}, hidden: false,
    addEventListener(name, listener) { this.listeners[name] = listener; },
    setAttribute() {}, append(...children) { this.children.push(...children); }};
}
function reviewerLabel() { return "team-a"; }
async function fetch() {
  return {ok: true, async text() { return "findings"; }};
}
"""
        assertions = r"""
(async () => {
  const run = {id: "run-1"};
  const detail = originalReport(run);
  const content = detail.children[2];
  detail.open = true;
  await detail.listeners.toggle();
  detail.open = false;
  await detail.listeners.toggle();
  detail.open = true;
  await detail.listeners.toggle();
  assert.equal(content.textContent, "findings");
  assert.strictEqual(originalReport(run), detail, "a poll after reopening reuses the attached reader");
  assert.strictEqual(reportReaders.get(run.id), detail);
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "const reportReaders = new Map();" + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_closed_report_reader_releases_body_and_fetches_it_again_when_reopened(self) -> None:
        code = dashboard._TEMPLATE.split("const reportReaders = new Map();", 1)[1].split("function savedLocation()", 1)[
            0
        ]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "report cache assertions did not complete"));
function node(tag, className = "", textContent = "") {
  return {tag, className, textContent, children: [], listeners: {}, hidden: false,
    addEventListener(name, listener) { this.listeners[name] = listener; },
    setAttribute() {}, append(...children) { this.children.push(...children); }};
}
function reviewerLabel() { return "team-a"; }
const reportText = "r".repeat(1024 * 1024);
let fetchCount = 0;
async function fetch() {
  fetchCount++;
  return {ok: true, async text() { return reportText; }};
}
"""
        assertions = r"""
(async () => {
  const detail = originalReport({id: "run-1"});
  const content = detail.children[2];
  detail.open = true;
  await detail.listeners.toggle();
  assert.equal(content.textContent.length, reportText.length);
  assert.equal(reportReaders.has("run-1"), true);
  detail.open = false;
  await detail.listeners.toggle();
  assert.equal(content.textContent, "");
  assert.equal(content.hidden, true);
  assert.equal(reportReaders.has("run-1"), true, "a closed reader stays registered while it is attached");
  detail.open = true;
  await detail.listeners.toggle();
  assert.equal(fetchCount, 2, "reopening an evicted report fetches it again");
  assert.equal(content.textContent.length, reportText.length);
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "const reportReaders = new Map();" + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_repository_inspection_timeout_covers_fetch_and_response_body(self) -> None:
        code = dashboard._TEMPLATE.split("async function inspectRepository(repo)", 1)[1].split(
            "async function suggestProfile(", 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "timeout assertions did not complete"));
const deadlines = [];
function setTimeout(callback) {
  const timer = {callback, cleared: false};
  deadlines.push(timer);
  return timer;
}
function clearTimeout(timer) { timer.cleared = true; }
function fireDeadline() {
  const timer = deadlines.at(-1);
  if (!timer.cleared) timer.callback();
}
const settingsObservation = 4;
function reconcileRepositoryObservation(data) { return data; }
let stallBody = false;
let bodyStarted = false;
let aborts = 0;
function fetch(url, {signal}) {
  return new Promise((resolve, reject) => {
    signal.addEventListener("abort", () => { if (!stallBody) aborts++; reject(new Error("aborted")); });
    if (!stallBody) return;
    resolve({ok: true, json: () => new Promise((bodyResolve, bodyReject) => {
      bodyStarted = true;
      signal.addEventListener("abort", () => { aborts++; bodyReject(new Error("aborted")); });
    })});
  });
}
"""
        assertions = r"""
(async () => {
  let pending = inspectRepository("projects/app");
  fireDeadline();
  await assert.rejects(pending, /timed out/);
  assert.equal(aborts, 1, "the deadline cancels the pending fetch");
  stallBody = true;
  bodyStarted = false;
  pending = inspectRepository("projects/app");
  for (let attempt = 0; attempt < 5 && !bodyStarted; attempt++) await new Promise((resolve) => setImmediate(resolve));
  assert.equal(bodyStarted, true, "response body reading started before the deadline fired");
  fireDeadline();
  await assert.rejects(pending, /timed out/);
  assert.equal(aborts, 2, "the deadline cancels the pending response body");
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "async function inspectRepository(repo)" + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def _assert_stalled_inspection_rejects_at_deadline(
        self, function_head: str, next_marker: str, call: str, stall_at: str
    ) -> None:
        code = dashboard._TEMPLATE.split(function_head, 1)[1].split(next_marker, 1)[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "deadline assertions did not complete"));
const deadlines = [];
function setTimeout(callback) {
  const timer = {callback, cleared: false};
  deadlines.push(timer);
  return timer;
}
function clearTimeout(timer) { timer.cleared = true; }
function fireDeadline() {
  const timer = deadlines.at(-1);
  if (!timer.cleared) timer.callback();
}
const settingsObservation = 4;
function reconcileRepositoryObservation(data) { return data; }
const stallAt = "STALL_AT";
let bodyStarted = false;
// The fetch ignores the abort signal, so only the deadline can settle the inspection.
function fetch() {
  return new Promise((resolve) => {
    if (stallAt === "body") {
      resolve({ok: true, json: () => { bodyStarted = true; return new Promise(() => {}); }});
    }
  });
}
""".replace("STALL_AT", stall_at)
        assertions = r"""
(async () => {
  const pending = CALL;
  if (stallAt === "body") {
    for (let attempt = 0; attempt < 5 && !bodyStarted; attempt++) await new Promise((resolve) => setImmediate(resolve));
    assert.equal(bodyStarted, true, "the response body read started before the deadline fired");
  }
  fireDeadline();
  await assert.rejects(pending, /timed out/);
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
""".replace("CALL", call)
        result = subprocess.run(
            ["node", "-"],
            input=harness + function_head + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_repository_inspection_deadline_rejects_when_fetch_never_settles(self) -> None:
        self._assert_stalled_inspection_rejects_at_deadline(
            "async function inspectRepository(repo)",
            "async function suggestProfile(",
            'inspectRepository("projects/app")',
            "fetch",
        )

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_repository_inspection_deadline_rejects_when_response_body_never_settles(self) -> None:
        self._assert_stalled_inspection_rejects_at_deadline(
            "async function inspectRepository(repo)",
            "async function suggestProfile(",
            'inspectRepository("projects/app")',
            "body",
        )

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_owner_inspection_deadline_rejects_when_fetch_never_settles(self) -> None:
        self._assert_stalled_inspection_rejects_at_deadline(
            "async function inspectOwnerSuggestion(repo)",
            '$("start-repo").addEventListener',
            'inspectOwnerSuggestion("projects/app")',
            "fetch",
        )

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_owner_inspection_deadline_rejects_when_response_body_never_settles(self) -> None:
        self._assert_stalled_inspection_rejects_at_deadline(
            "async function inspectOwnerSuggestion(repo)",
            '$("start-repo").addEventListener',
            'inspectOwnerSuggestion("projects/app")',
            "body",
        )

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_suggest_profile_ignores_superseded_errors_and_shows_invalid_checkout(self) -> None:
        code = dashboard._TEMPLATE.split("async function suggestProfile(", 1)[1].split(
            "async function inspectOwnerSuggestion", 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "suggestion assertions did not complete"));
const DATA = {setup: {root: "/repos"}, settings_error: ""};
const input = {value: "projects/a"};
const elements = {"start-check": {hidden: true, addEventListener() {}},
  "start-btn": {disabled: false}, "start-profile": {value: "team-a"}};
const $ = (id) => id === "start-repo" ? input : elements[id];
let suggestGeneration = 1, settingsRefreshGeneration = 0;
let startRootNeedsCheck = false;
let status = "";
let checkedRepository = null, explicitProfile = null, autoProfile = "", autoProfileSource = "", ownerSuggestion = null;
function act(text) { status = text; }
function actCheckout(text) { status = text; }
let rejectOld;
let inspectionCount = 0;
let failInspection = false;
async function inspectRepository() {
  inspectionCount++;
  if (failInspection) throw new Error("permission denied");
  if (inspectionCount === 1) return new Promise((_resolve, reject) => { rejectOld = reject; });
  if (inspectionCount === 2) return {valid: false, reason: "Checkout is missing."};
  return {valid: true, repository: "projects/a", canonical_path: "/repos/projects/a", profile: null};
}
let rejectOwner;
async function inspectOwnerSuggestion() { return new Promise((_resolve, reject) => { rejectOwner = reject; }); }
"""
        assertions = r"""
(async () => {
  const oldCheck = suggestProfile();
  input.value = "projects/b";
  suggestGeneration++;
  input.value = "projects/a";
  suggestGeneration++;
  status = "Current checkout B status";
  rejectOld(new Error("timed out"));
  await oldCheck;
  assert.equal(status, "Current checkout B status", "a superseded failure cannot overwrite current feedback");
  checkedRepository = {input: "projects/a", key: "projects/a"};
  ownerSuggestion = {input: "projects/a", profile: "team-a"};
  autoProfile = "team-a";
  autoProfileSource = "suggestion";
  elements["start-btn"].disabled = false;
  elements["start-check"].hidden = true;
  await suggestProfile();
  assert.equal(status, "Checkout is missing.", "invalid checkouts show their validation error");
  assert.equal(checkedRepository, null, "a failed current check clears the previous checkout");
  assert.equal(ownerSuggestion, null, "a failed current check clears the previous suggestion");
  assert.equal(elements["start-btn"].disabled, true, "Start remains disabled after a failed current check");
  assert.equal(elements["start-check"].hidden, false, "a failed current check exposes the recheck button");
  const oldOwner = suggestProfile();
  await new Promise((resolve) => setImmediate(resolve));
  input.value = "projects/b";
  suggestGeneration++;
  input.value = "projects/a";
  suggestGeneration++;
  status = "New owner suggestion feedback";
  rejectOwner(new Error("owner lookup failed"));
  await oldOwner;
  assert.equal(status, "New owner suggestion feedback", "a superseded owner failure cannot overwrite current feedback");
  checkedRepository = {input: "projects/a", key: "projects/a"};
  ownerSuggestion = {input: "projects/a", profile: "team-a"};
  autoProfile = "team-a";
  autoProfileSource = "suggestion";
  elements["start-btn"].disabled = false;
  elements["start-check"].hidden = true;
  failInspection = true;
  await suggestProfile();
  assert.equal(checkedRepository, null, "a current inspection exception clears the old checkout");
  assert.equal(ownerSuggestion, null);
  assert.equal(elements["start-btn"].disabled, true);
  assert.equal(elements["start-check"].hidden, false);
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "async function suggestProfile(" + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_suggest_profile_rechecks_a_fresh_result_against_refreshed_settings(self) -> None:
        code = dashboard._TEMPLATE.split("async function suggestProfile(", 1)[1].split(
            "async function inspectOwnerSuggestion", 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true));
const elements = {"start-repo": {value: "projects/app"}, "start-profile": {value: ""},
  "start-btn": {disabled: false}, "start-check": {hidden: true, addEventListener() {}}};
const $ = (id) => elements[id];
const DATA = {profiles: []};
let suggestGeneration = 0, explicitProfile = null, autoProfile = "", autoProfileSource = "", ownerSuggestion = null;
let startRootNeedsCheck = false, settingsRefreshGeneration = 0;
let checkedRepository = null;
let inspection = 0, refreshes = 0, checkoutMessage = "", ownerInput = "";
let ownerResponse = {canonical_path: "/repos/projects/app", profile: "team-a", reason: "Suggested profile team-a."};
let populateProfiles = true;
function actCheckout(value) { checkoutMessage = value; }
function act() {}
async function inspectRepository() {
  inspection++;
  return inspection === 1
    ? {valid: true, stale: true, reason: "stale dashboard mapping", mapping: null,
       repository: "projects/app", canonical_path: "/repos/projects/app"}
    : {valid: true, stale: false, request_observation: 2, mapping: null, profile: null,
       repository: "projects/app", canonical_path: "/repos/projects/app"};
}
async function refresh() { refreshes++; return true; }
async function inspectOwnerSuggestion(path) {
  ownerInput = path;
  if (populateProfiles) DATA.profiles = [{name: "team-b", repos: ["projects/app"]}];
  return ownerResponse;
}
"""
        assertions = r"""
(async () => {
  await suggestProfile();
  assert.equal(refreshes, 1, "a stale result waits for a current settings poll");
  assert.equal(inspection, 2, "the current checkout is checked again after the poll");
  assert.equal(elements["start-profile"].value, "team-b", "a refreshed mapping wins over the late owner suggestion");
  assert.match(checkoutMessage, /Mapped reviewer team-b/);
  assert.equal(ownerInput, "/repos/projects/app", "owner lookup receives the validated canonical checkout");
  DATA.profiles = [];
  populateProfiles = false;
  elements["start-profile"].value = "";
  ownerResponse = {canonical_path: "/repos/projects/app", profile: "team-a", mapping: "team-a"};
  await suggestProfile();
  assert.equal(elements["start-profile"].value, "team-a", "a late mapping response selects its current reviewer");
  assert.equal(checkoutMessage, "Mapped reviewer team-a.",
    "mapping feedback does not mention an undefined suggestion reason");
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "async function suggestProfile(" + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_suggest_profile_drops_an_owner_profile_removed_during_the_lookup(self) -> None:
        code = dashboard._TEMPLATE.split("async function suggestProfile(", 1)[1].split(
            "async function inspectOwnerSuggestion", 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true));
const elements = {"start-repo": {value: "projects/app"}, "start-profile": {value: ""},
  "start-btn": {disabled: false}, "start-check": {hidden: true, addEventListener() {}}};
const $ = (id) => elements[id];
const DATA = {profiles: [{name: "team-a", repos: []}]};
let suggestGeneration = 0, explicitProfile = null, autoProfile = "", autoProfileSource = "", ownerSuggestion = null;
let startRootNeedsCheck = false, settingsRefreshGeneration = 0, checkedRepository = null, checkoutMessage = "";
function actCheckout(value) { checkoutMessage = value; }
async function inspectRepository() {
  return {valid: true, stale: false, mapping: null, profile: null, repository: "projects/app",
    canonical_path: "/repos/projects/app"};
}
async function inspectOwnerSuggestion() {
  // A settings poll removes team-a while the owner lookup is still in flight.
  DATA.profiles = [{name: "team-b", repos: []}];
  return {profile: "team-a", reason: "GitHub owner 'team-a' is your account.", valid: true,
    canonical_path: "/repos/projects/app"};
}
"""
        assertions = r"""
(async () => {
  await suggestProfile();
  assert.equal(ownerSuggestion, null, "a removed owner profile is not stored");
  assert.equal(autoProfile, "", "no automatic reviewer is kept");
  assert.equal(autoProfileSource, "", "no suggestion source is kept");
  assert.equal(elements["start-profile"].value, "", "manual selection stays available");
  assert.doesNotMatch(checkoutMessage, /Suggested profile team-a/, "the removed profile is not displayed");
  assert.match(checkoutMessage, /No owner profile is available/);
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "async function suggestProfile(" + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_suggest_profile_blocks_start_when_owner_check_reports_an_invalid_checkout(self) -> None:
        code = dashboard._TEMPLATE.split("async function suggestProfile(", 1)[1].split(
            "async function inspectOwnerSuggestion", 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true));
const elements = {"start-repo": {value: "projects/app"}, "start-profile": {value: ""},
  "start-btn": {disabled: false}, "start-check": {hidden: true, addEventListener() {}}};
const $ = (id) => elements[id];
const DATA = {setup: {root: ""}, profiles: []};
let suggestGeneration = 0, explicitProfile = null, autoProfile = "", autoProfileSource = "", ownerSuggestion = null;
let startRootNeedsCheck = false, settingsRefreshGeneration = 0, checkedRepository = null, checkoutMessage = "";
let ownerMode = "invalid";
function actCheckout(value) { checkoutMessage = value; }
async function inspectRepository() {
  return {valid: true, stale: false, mapping: null, profile: null, repository: "projects/app",
    canonical_path: "/repos/projects/app"};
}
async function inspectOwnerSuggestion() {
  if (ownerMode === "throw") throw new Error("owner lookup failed");
  return {valid: false, reason: "The checkout was removed."};
}
"""
        assertions = r"""
(async () => {
  await suggestProfile();
  assert.equal(checkedRepository, null, "an invalid owner check discards the checkout");
  assert.equal(ownerSuggestion, null);
  assert.equal(startRootNeedsCheck, true, "Start needs a fresh check");
  assert.equal(elements["start-btn"].disabled, true, "Start is disabled");
  assert.equal(elements["start-check"].hidden, false, "the check control is shown");
  assert.equal(checkoutMessage, "The checkout was removed.", "the owner reason is shown");

  ownerMode = "throw";
  elements["start-btn"].disabled = false;
  elements["start-check"].hidden = true;
  startRootNeedsCheck = false;
  await suggestProfile();
  assert.equal(elements["start-btn"].disabled, false, "a failed optional owner lookup keeps a valid checkout usable");
  assert.equal(elements["start-check"].hidden, true);
  assert.equal(checkedRepository.canonicalPath, "/repos/projects/app");
  assert.match(checkoutMessage, /Owner suggestion is unavailable/);
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "async function suggestProfile(" + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_owner_mapping_is_not_restored_after_a_newer_refresh_removes_it(self) -> None:
        code = dashboard._TEMPLATE.split("async function suggestProfile(", 1)[1].split(
            "async function inspectOwnerSuggestion", 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true));
const elements = {"start-repo": {value: "projects/app"}, "start-profile": {value: ""},
  "start-btn": {disabled: false}, "start-check": {hidden: true, addEventListener() {}}};
const $ = (id) => elements[id];
const DATA = {profiles: []};
let suggestGeneration = 0, explicitProfile = null, autoProfile = "", autoProfileSource = "", ownerSuggestion = null;
let startRootNeedsCheck = false, checkedRepository = null, settingsRefreshGeneration = 0;
let checkoutMessage = "", releaseOwner = null;
function actCheckout(value) { checkoutMessage = value; }
async function inspectRepository() {
  return {valid: true, stale: false, mapping: null, profile: null,
    repository: "projects/app", canonical_path: "/repos/projects/app"};
}
async function inspectOwnerSuggestion() {
  DATA.profiles = [{name: "team-b", repos: ["projects/app"]}]; // the owner lookup sees mapping B
  await new Promise((resolve) => { releaseOwner = resolve; });
  return {canonical_path: "/repos/projects/app", profile: "team-b", mapping: "team-b", reason: "Mapped to team-b."};
}
"""
        assertions = r"""
(async () => {
  const pending = suggestProfile();
  await new Promise((resolve) => setImmediate(resolve));
  DATA.profiles = []; // a newer refresh no longer shows mapping B
  settingsRefreshGeneration++;
  releaseOwner();
  await pending;
  assert.equal(elements["start-profile"].value, "", "the refreshed selection is kept");
  assert.equal(autoProfile, "");
  assert.equal(autoProfileSource, "", "a removed mapping is not labelled as mapped");
  assert.match(checkoutMessage, /Repository mapping changed/, "the user is told the mapping changed");
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "async function suggestProfile(" + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_suggest_profile_discards_checkout_and_owner_results_from_previous_root(self) -> None:
        code = dashboard._TEMPLATE.split("async function suggestProfile(", 1)[1].split(
            "async function inspectOwnerSuggestion", 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true));
const elements = {"start-repo": {value: "projects/app"}, "start-profile": {value: ""},
  "start-btn": {disabled: false}, "start-check": {hidden: true, addEventListener() {}}};
const $ = (id) => elements[id];
let DATA = {setup: {root: "/repos-a"}, profiles: []};
let suggestGeneration = 1, explicitProfile = null, autoProfile = "", autoProfileSource = "";
let ownerSuggestion = null, checkedRepository = null, startRootNeedsCheck = false, settingsRefreshGeneration = 0;
let status = "", resolveCheckout, resolveOwner, inspections = 0;
function actCheckout(value) { status = value; }
async function inspectRepository() {
  inspections++;
  if (inspections === 1) return new Promise((resolve) => { resolveCheckout = resolve; });
  if (inspections === 2) return {valid: true, root: "/repos-b", repository: "projects/app", mapping: null,
    profile: null, canonical_path: "/repos-b/projects/app"};
  return {valid: true, root: "/repos-c", repository: "projects/app", mapping: "team-b",
    profile: "team-b", canonical_path: "/repos-c/projects/app"};
}
async function inspectOwnerSuggestion() { return new Promise((resolve) => { resolveOwner = resolve; }); }
"""
        assertions = r"""
(async () => {
  const oldRootCheck = suggestProfile();
  DATA.setup.root = "/repos-b";
  resolveCheckout({valid: true, root: "/repos-a", repository: "projects/app", canonical_path: "/repos-a/projects/app"});
  await oldRootCheck;
  assert.equal(checkedRepository, null, "a checkout response from the old root is discarded");
  assert.equal(startRootNeedsCheck, true);
  assert.equal(elements["start-btn"].disabled, true);
  assert.equal(elements["start-check"].hidden, false, "an inspection-detected root change exposes a recheck button");

  startRootNeedsCheck = false;
  elements["start-btn"].disabled = false;
  const oldOwnerCheck = suggestProfile();
  await new Promise((resolve) => setImmediate(resolve));
  suggestGeneration++;
  DATA.setup.root = "/repos-c";
  await suggestProfile();
  assert.equal(checkedRepository.root, "/repos-c", "the new checkout check replaces the old one");
  assert.equal(elements["start-btn"].disabled, false, "the current successful check enables Start");
  resolveOwner({canonical_path: "/repos-b/projects/app", profile: "team-a", reason: "old root suggestion"});
  await oldOwnerCheck;
  assert.equal(checkedRepository.root, "/repos-c", "an obsolete lookup cannot clear a newer checkout check");
  assert.equal(ownerSuggestion, null, "an obsolete lookup cannot write a stale reviewer suggestion");
  assert.equal(startRootNeedsCheck, false);
  assert.equal(elements["start-btn"].disabled, false, "an obsolete lookup cannot disable Start");
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "async function suggestProfile(" + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_degraded_saved_attempt_keeps_its_stop_control(self) -> None:
        code = dashboard._TEMPLATE.split("function renderAttempt(", 1)[1].split("const reportReaders = new Map();", 1)[
            0
        ]
        harness = r"""
const assert = require("node:assert/strict");
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; this.attrs = {}; }
  append(...items) { this.children.push(...items); }
  setAttribute(key, value) { this.attrs[key] = value; }
  querySelector() { return null; }
  get childElementCount() { return this.children.length; }
}
function node(tag, cls, text) { const el = new Element(tag); el.className = cls; el.textContent = text; return el; }
function reviewerLabel(run) { return run.profile; }
function attemptPill(status) { return node("span", "", status); }
function groupButton(label) { return node("button", "", label); }
function isOutstanding(run) { return ["pending", "queued", "running", "stopping"].includes(run.status); }
function reportCell() { return node("div", "", ""); }
function requestLink() { return node("a", "", ""); }
const reportReaders = new Map();
const evidenceOpenSelection = new Set();
const DATA = {settings_error: "invalid config", profiles: []};
const GROUPED_ACTIONS = true, SERVED = true;
"""
        assertions = r"""
const row = renderAttempt({id: "req-1"}, {id: "run-1", profile: "team-a", status: "pending"}, new Set());
const buttons = row.children.flatMap((child) => child.children || []).filter((child) => child.tag === "button");
assert(buttons.some((button) => button.textContent === "Cancel pending attempt"),
  "pending attempts remain stoppable with invalid settings");
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "function renderAttempt(" + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_group_reviewer_draft_survives_missing_settings_and_drops_removed_profiles(self) -> None:
        code = dashboard._TEMPLATE.split("function reviewerDraftSelection()", 1)[1].split(
            "function rememberReviewerSelection()", 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
let groupReviewerDraft = new Set(["team-a", "removed"]);
let DATA = {settings_error: "invalid", profiles: []};
"""
        assertions = r"""
let selected = reviewerDraftSelection();
assert.deepEqual([...selected], ["team-a", "removed"], "degraded rendering preserves the entire draft");
DATA = {setup: {ready: false}, profiles: []};
selected = reviewerDraftSelection();
assert.deepEqual([...selected], ["team-a", "removed"], "missing settings preserve selected reviewers");
DATA = {setup: {ready: true}, profiles: [{name: "team-a"}]};
selected = reviewerDraftSelection();
assert.deepEqual([...selected], ["team-a"], "recovery restores still-available reviewers only");
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "function reviewerDraftSelection()" + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_latest_checkout_stays_disabled_after_a_pending_check_if_settings_degrade(self) -> None:
        code = dashboard._TEMPLATE.split("function restoreLatestButtons(group)", 1)[1].split("\n}", 1)[0]
        harness = r"""
const assert = require("node:assert/strict");
const buttons = [{dataset: {group: "req-1"}, disabled: false}, {dataset: {group: "req-2"}, disabled: false}];
const DATA = {settings_error: "invalid settings"};
const $ = () => ({querySelectorAll: () => buttons});
"""
        assertions = r"""
restoreLatestButtons("req-1");
assert.equal(buttons[0].disabled, true, "a pending completion cannot re-enable Latest with invalid settings");
assert.equal(buttons[1].disabled, false, "other saved requests are unchanged");
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "function restoreLatestButtons(group)" + code + "\n}" + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_saved_group_action_error_refreshes_after_worker_launch_failure(self) -> None:
        code = dashboard._TEMPLATE.split("async function reportGroupActionError(err, showStatus)", 1)[1].split(
            "\n}", 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "group action assertions did not complete"));
const refreshCalls = [];
async function refresh(options) { refreshCalls.push(options); return true; }
let message = "";
function showStatus(value) { message = value; }
"""
        assertions = r"""
(async () => {
  await reportGroupActionError(Object.assign(new Error("worker launch failed"), {savedRequestId: "req-1"}), showStatus);
  assert.deepEqual(refreshCalls, [{afterAction: true}]);
  assert.equal(message, "worker launch failed", "the launch error replaces the refresh status");
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "async function reportGroupActionError(err, showStatus)" + code + "\n}" + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_saved_group_action_error_notes_when_refresh_fails(self) -> None:
        code = dashboard._TEMPLATE.split("async function reportGroupActionError(err, showStatus)", 1)[1].split(
            "\n}", 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "group action assertions did not complete"));
let refreshResult = true;
async function refresh() { return refreshResult; }
let message = "";
function showStatus(value) { message = value; }
"""
        assertions = r"""
(async () => {
  const saved = () => Object.assign(new Error("worker launch failed."), {savedRequestId: "req-1"});
  await reportGroupActionError(saved(), showStatus);
  assert.equal(message, "worker launch failed.", "a successful refresh shows only the launch error");
  refreshResult = false;
  await reportGroupActionError(saved(), showStatus);
  assert.match(message, /^worker launch failed\. .*may be out of date/, "a failed refresh adds the out-of-date note");
  assert.ok(message.includes("worker launch failed."), "the launch error is kept");
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "async function reportGroupActionError(err, showStatus)" + code + "\n}" + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_profile_save_does_not_select_a_profile_missing_from_refreshed_settings(self) -> None:
        code = dashboard._TEMPLATE.split('$("setup-profile-form").addEventListener', 1)[1].split(
            "function resetSetupCheck()", 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "profile save assertions did not complete"));
const elements = {
  "setup-profile-form": {addEventListener(_event, handler) { this.handler = handler; }},
  "setup-profile-name": {value: "new-team"},
  "setup-profile-limit": {valueAsNumber: 5},
  "setup-profile-status": {textContent: ""},
  "setup-auth-profile": {value: "existing"},
};
const $ = (id) => elements[id];
const DATA = {profiles: []};
let pendingProfileSelection = "";
let signInShown = false;
function showSignIn() { signInShown = true; }
function saveSetup(_event, _action, _body, _status, onSaved) { onSaved(); }
"""
        assertions = r"""
(async () => {
  await elements["setup-profile-form"].handler({preventDefault() {}});
  assert.equal(elements["setup-profile-status"].textContent,
    "Profile was saved, but current settings no longer contain it.");
  assert.equal(elements["setup-profile-name"].value, "new-team");
  assert.equal(elements["setup-auth-profile"].value, "existing");
  assert.equal(signInShown, false);
  assert.equal(pendingProfileSelection, "new-team", "selection remains pending until a valid settings poll");
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + '$("setup-profile-form").addEventListener' + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_start_requires_a_current_successful_checkout_check(self) -> None:
        input_code = dashboard._TEMPLATE.split('$("start-repo").addEventListener("input",', 1)[1].split(
            "let repoCheck", 1
        )[0]
        click_code = dashboard._TEMPLATE.split('$("start-btn").addEventListener', 1)[1].split(
            '$("start-repo").addEventListener("keydown"', 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
const elements = {
  "start-repo": {value: "projects/app", addEventListener(_name, handler) { this.input = handler; }},
  "start-profile": {value: "team-a"},
  "start-btn": {disabled: false, addEventListener(_name, handler) { this.click = handler; }},
  "start-check": {hidden: true},
};
const $ = (id) => elements[id];
const DATA = {setup: {root: "/repos"}, profiles: [{name: "team-a"}]};
let checkedRepository = {
  input: "projects/app", key: "projects/app", canonicalPath: "/repos/projects/app", root: "/repos",
};
let ownerSuggestion = null, explicitProfile = null, autoProfile = "team-a", autoProfileSource = "mapping";
let startRootNeedsCheck = false, suggestGeneration = 0, suggestTimer = null, started = null, checkoutMessage = "";
function act() {}
function actCheckout(text) { checkoutMessage = text; }
function clearTimeout() {}
function setTimeout() { return 1; }
async function suggestProfile() {}
async function startReview(repo, profile, fallback) { started = {repo, profile, fallback}; }
"""
        assertions = r"""
elements["start-repo"].value = "projects/other ";
startRepositoryInput();
elements["start-repo"].input();
assert.equal(checkedRepository, null, "editing the path invalidates its previous successful check");
assert.equal(elements["start-btn"].disabled, true, "Start stays disabled until the new check succeeds");
assert.equal(elements["start-check"].hidden, false, "the checkout recheck is available");
elements["start-btn"].click();
assert.equal(started, null, "the click handler also rejects an unchecked path");
assert.match(checkoutMessage, /Check the current repository path/);
checkedRepository = {
  input: "projects/other ", key: "projects/other", canonicalPath: "/repos/projects/other", root: "/repos",
};
elements["start-btn"].disabled = false;
elements["start-btn"].click();
assert.equal(started.repo, "projects/other ", "Start preserves the exact checked repository spelling");
"""
        program = harness + 'function startRepositoryInput() { $("start-repo").addEventListener("input",' + input_code
        program += '\n}\n$("start-btn").addEventListener' + click_code + assertions
        result = subprocess.run(
            ["node", "-"], input=program, text=True, capture_output=True, timeout=NODE_TIMEOUT, check=False
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_start_omits_automatic_mapping_but_sends_explicit_reviewer(self) -> None:
        code = dashboard._TEMPLATE.split('$("start-btn").addEventListener', 1)[1].split(
            '$("start-repo").addEventListener', 1
        )[0]
        api_code = dashboard._TEMPLATE.split("async function api(", 1)[1].split("function fillRepos()", 1)[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "start body assertions did not complete"));
const elements = {
  "start-repo": {value: "projects/app", addEventListener() {}},
  "start-profile": {value: "team-a"},
  "start-btn": {disabled: false, addEventListener(name, fn) { this.click = fn; }},
  "start-check": {hidden: true},
};
const $ = (id) => elements[id];
let explicitProfile = null;
let autoProfile = "team-a";
let autoProfileSource = "mapping";
let startRootNeedsCheck = false;
let suggestGeneration = 0;
const DATA = {setup: {root: "/repos"}, profiles: [{name: "team-a"}]};
let checkedRepository = {input: "projects/app", canonicalPath: "/repos/projects/app", root: "/repos"};
let ownerSuggestion = {input: "projects/app", profile: "team-a", canonicalPath: "/repos/projects/app"};
let action = "";
let checkoutMessage = "";
const sent = [];
function act(text) { action = text; }
function actCheckout(text) { checkoutMessage = text; }
function refresh() {}
async function fetch(path, init) {
  sent.push({path, body: JSON.parse(init.body)});
  return {ok: true, async json() { return {launch: ""}; }};
}
"""
        assertions = r"""
(async () => {
  const flush = () => new Promise((resolve) => setImmediate(resolve));
  const lastBody = () => sent.at(-1).body;
  startRootNeedsCheck = true;
  elements["start-btn"].click();
  assert.equal(sent.length, 0, "a root change blocks Start until another checkout check succeeds");
  assert.match(checkoutMessage, /Check the checkout again/);
  startRootNeedsCheck = false;

  elements["start-btn"].click();
  await flush();
  assert.deepEqual(lastBody(), {
    repo: "projects/app", expected_root: "/repos", expected_checkout: "/repos/projects/app",
  }, "a displayed mapping sends no explicit reviewer and binds to the checked checkout");

  explicitProfile = "team-a";
  elements["start-btn"].click();
  await flush();
  assert.deepEqual(lastBody(), {
    repo: "projects/app", profile: "team-a", expected_root: "/repos", expected_checkout: "/repos/projects/app",
  }, "a manual choice is sent as an explicit reviewer with the checkout expectation");

  explicitProfile = null;
  autoProfileSource = "suggestion";
  elements["start-btn"].click();
  await flush();
  assert.deepEqual(lastBody(), {
    repo: "projects/app", expected_root: "/repos", expected_checkout: "/repos/projects/app",
    fallback_profile: "team-a", fallback_checkout: "/repos/projects/app",
  }, "the owner suggestion is a server-side fallback bound to its checked checkout");

  ownerSuggestion.canonicalPath = "/repos/projects/old";
  elements["start-btn"].click();
  await flush();
  assert.equal("fallback_profile" in lastBody(), false,
    "a stale owner suggestion is not sent for the current checkout");
  assert.equal(lastBody().expected_checkout, "/repos/projects/app");
  ownerSuggestion.canonicalPath = "/repos/projects/app";

  explicitProfile = "team-b";
  elements["start-profile"].value = "";
  sent.length = 0;
  elements["start-btn"].click();
  await flush();
  assert.equal(sent.length, 0, "a removed explicit reviewer requires a new choice");
  assert.match(action, /no longer available/);

  explicitProfile = "";
  autoProfileSource = "mapping";
  elements["start-btn"].click();
  await flush();
  assert.equal("profile" in lastBody(), false, "clearing the selection returns to the current mapping");

  const beforeRetarget = sent.length;
  elements["start-btn"].click();
  checkedRepository = {input: "projects/app", canonicalPath: "/repos/projects/other", root: "/repos"};
  await flush();
  assert.equal(sent.length, beforeRetarget + 1, "the retargeted click sends exactly one request");
  assert.equal(lastBody().expected_checkout, "/repos/projects/app",
    "Start still sends the originally checked canonical path after the checked path is retargeted");
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "async function api(" + api_code + '$("start-btn").addEventListener' + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_start_checkout_mismatch_exposes_recheck_control(self) -> None:
        code = dashboard._TEMPLATE.split("async function startReview(", 1)[1].split("function fillRepos()", 1)[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "start mismatch assertions did not complete"));
const elements = {"start-repo": {value: "projects/app"}, "start-profile": {value: "team-a"},
  "start-btn": {disabled: false}, "start-check": {hidden: true}};
const $ = (id) => elements[id];
const DATA = {setup: {root: "/repos"}};
let suggestGeneration = 0;
let checkedRepository = {input: "projects/app", canonicalPath: "/repos/projects/app"};
let ownerSuggestion = {input: "projects/app", profile: "team-a", canonicalPath: "/repos/projects/app"};
let startRootNeedsCheck = false;
let explicitProfile = null, autoProfile = "team-a", autoProfileSource = "suggestion";
let checkoutMessage = "";
let actionMessage = "";
let refreshes = 0;
function act(text) { actionMessage = text; }
function actCheckout(text) { checkoutMessage = text; }
async function api() { throw new Error("The selected checkout changed. Check the repository path again."); }
function refresh() { refreshes++; }
"""
        assertions = r"""
(async () => {
  await startReview("projects/app", null, true);
  assert.equal(checkedRepository, null);
  assert.equal(ownerSuggestion, null);
  assert.equal(autoProfile, "");
  assert.equal(autoProfileSource, "");
  assert.equal(elements["start-profile"].value, "");
  assert.equal(startRootNeedsCheck, true);
  assert.equal(elements["start-btn"].disabled, true);
  assert.equal(elements["start-check"].hidden, false);
  assert.match(checkoutMessage, /Check the repository again/);
  assert.match(actionMessage, /Not started/);
  assert.equal(refreshes, 1);
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "async function startReview(" + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_old_start_mismatch_does_not_clear_a_new_checkout_check(self) -> None:
        code = dashboard._TEMPLATE.split("async function startReview(", 1)[1].split("function fillRepos()", 1)[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "old start assertions did not complete"));
const elements = {"start-repo": {value: "projects/app"}, "start-btn": {disabled: false}, "start-check": {hidden: true}};
const $ = (id) => elements[id];
const DATA = {setup: {root: "/repos"}};
let suggestGeneration = 0;
let checkedRepository = {input: "projects/app", canonicalPath: "/repos/projects/app"};
let ownerSuggestion = null;
let startRootNeedsCheck = false;
let checkoutMessage = "";
let rejectStart;
function act() {}
function actCheckout(text) { checkoutMessage = text; }
async function api() { return new Promise((_resolve, reject) => { rejectStart = reject; }); }
function refresh() {}
"""
        assertions = r"""
(async () => {
  const oldStart = startReview("projects/app", null, true);
  await new Promise((resolve) => setImmediate(resolve));
  const checkedB = {input: "projects/app", canonicalPath: "/repos/projects/other"};
  checkedRepository = checkedB;
  suggestGeneration++;
  rejectStart(new Error("The selected checkout changed. Check the repository path again."));
  await oldStart;
  assert.equal(checkedRepository, checkedB, "a delayed mismatch cannot invalidate a newer checkout inspection");
  assert.equal(startRootNeedsCheck, false);
  assert.equal(elements["start-btn"].disabled, false);
  assert.equal(elements["start-check"].hidden, true);
  assert.equal(checkoutMessage, "");
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "async function startReview(" + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_history_rerun_does_not_borrow_start_form_checkout_check(self) -> None:
        code = dashboard._TEMPLATE.split('$("runs").addEventListener("click", (e) => {', 1)[1].split(
            '$("group-search")', 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
let started;
const runAgain = {dataset: {repo: "projects/app", profile: "team-a", scope: '["--base","X","--dir","Y","--agent"]',
  hasSavedScope: "true"}};
const event = {target: {closest(selector) { return selector === "button[data-repo]" ? runAgain : null; }}};
const runs = {addEventListener(_name, handler) { this.handler = handler; }};
const $ = () => runs;
function rerunReview(...args) { started = args; }
function openReport() {}
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + '$("runs").addEventListener("click", (e) => {' + code + '\n$("runs").handler(event);\n'
            'assert.deepEqual(started, ["projects/app", "team-a", ["--base", "X", "--dir", "Y", "--agent"], true]);\n',
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_history_action_label_and_scope_metadata(self) -> None:
        action = dashboard._TEMPLATE.split("function actionCell(r) {", 1)[1].split("function renderRuns", 1)[0]
        result = subprocess.run(
            ["node", "-"],
            input=r"""
const assert = require("node:assert/strict");
function node(_tag, _className, text = "") {
  return {textContent: text, dataset: {}, children: [], append(child) { this.children.push(child); }};
}
const SERVED = true;
const r = {repository: "projects/app", profile: "team-a",
  request_id: "run-1",
  evidence: {replay_args: ["--base", "X", "--dir", "Y", "--agent"]}};
"""
            + "function actionCell(r) {"
            + action
            + r"""
const cell = actionCell(r);
const button = cell.children[0];
assert.equal(button.textContent, "Run again with same scope");
assert.equal(button.id, "rerun-run-1");
assert.equal(button.dataset.scope, JSON.stringify(r.evidence.replay_args));
const legacy = actionCell({repository: "projects/app", profile: "team-a", request_id: "run-2"}).children[0];
assert.equal(legacy.textContent, "Run again with default scope");
assert.equal(legacy.dataset.hasSavedScope, "false");
""",
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_rerun_focus_identity_uses_the_saved_run_id(self) -> None:
        identity = dashboard._TEMPLATE.split("function focusIdentity(target) {", 1)[1].split(
            "function restoreRenderedFocus", 1
        )[0]
        result = subprocess.run(
            ["node", "-"],
            input=r"""
const assert = require("node:assert/strict");
const CSS = {escape: (value) => value};
const target = {id: "rerun-run-1", matches: (selector) => selector === 'button[data-repo]'};
function focusIdentity(target) {
"""
            + identity
            + r"""
assert.equal(focusIdentity(target), "#rerun-run-1");
""",
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_latest_handler_inspects_tilde_path_and_discards_result_after_settings_degrade(self) -> None:
        branch = dashboard._TEMPLATE.split('if (action === "latest") {', 1)[1].split("\n  const profile =", 1)[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "Latest assertions did not complete"));
let DATA = {setup: {root: "/repos"}};
let groupDraftId = 1, navigationGeneration = 1;
const location = {hash: "#request/req-1"};
const groupActionMessages = new Map();
const pendingLatestChecks = new Set();
const status = {textContent: ""};
const $ = (id) => id === "req-1-action-status" ? status : {querySelectorAll: () => []};
function restoreLatestButtons() {}
let inspected = "", initialized = [];
let inspect;
function newRequestPathError(repo, canonicalPath) {
  return /[\r\n\u2028\u2029]/.test(repo + canonicalPath)
    ? "This checkout path contains a line break and cannot be entered in a new request." : "";
}
function inspectRepository(repo) { inspected = repo; return inspect(); }
function setUpNewRequest(...args) { initialized.push(args); }
async function invoke(checkout) {
  const action = "latest", group = "req-1", run = "";
  const button = {dataset: {checkout: checkout}, disabled: false};
  """
        assertions = r"""
(async () => {
  inspect = async () => ({valid: true, repository: "~team/app", canonical_path: "/repos/~team/app", root: "/repos"});
await invoke("~team/app");
assert.equal(inspected, "./~team/app", "literal tilde checkout is inspected as a relative path");
assert.deepEqual(initialized, [["/repos/~team/app", "/repos/~team/app", "~team/app"]],
  "Latest submits the checked absolute path while preserving the configured repository key");
initialized = [];
let resolveInspection;
inspect = () => new Promise((resolve) => { resolveInspection = resolve; });
const pending = invoke("projects/app");
await Promise.resolve();
DATA = {settings_error: "invalid settings", setup: {root: "/repos"}};
resolveInspection({valid: true, repository: "projects/app", canonical_path: "/repos/projects/app", root: "/repos"});
await pending;
assert.deepEqual(initialized, [], "a pending Latest response is ignored after settings become invalid");
assert.match(status.textContent, /settings became invalid/);
DATA = {setup: {root: "/repos-a"}};
let resolveOldRoot;
inspect = () => new Promise((resolve) => { resolveOldRoot = resolve; });
const oldRootCheck = invoke("projects/app");
await Promise.resolve();
DATA = {setup: {root: "/repos-b"}};
resolveOldRoot({valid: true, repository: "projects/app", canonical_path: "/repos-b/projects/app", root: "/repos-b"});
await oldRootCheck;
assert.deepEqual(initialized, [], "a poll cannot rebind an in-flight Latest check to its new root");
assert.match(status.textContent, /root changed/);
DATA = {setup: {root: "/repos"}};
inspect = async () => ({
  valid: true, repository: "projects/app", canonical_path: "/repos/projects/\u2028app", root: "/repos"
});
await invoke("projects/app");
assert.deepEqual(initialized, [], "Latest does not prepare a draft for an invalid canonical path");
assert.match(status.textContent, /line break/);
const answer = {valid: true, repository: "projects/app", canonical_path: "/repos/projects/app", root: "/repos"};
inspect = async () => ({...answer, same_checkout: false});
await invoke("projects/alias");
assert.deepEqual(initialized, [], "a saved key that now leads to another checkout is refused");
assert.match(status.textContent, /root changed/);
inspect = async () => ({...answer, same_checkout: true});
await invoke("projects/APP");
assert.deepEqual(initialized, [["/repos/projects/app", "/repos/projects/app", "projects/app"]],
  "Latest accepts a request saved with another spelling of the same folder");
completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + '  if (action === "latest") {' + branch + "\n}\n" + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_valid_repository_check_enables_mapping_controls(self) -> None:
        handler = dashboard._TEMPLATE.split('$("setup-repo-form").addEventListener("submit", async (event) => {', 1)[
            1
        ].split('$("setup-map-form").addEventListener', 1)[0]
        controls = dashboard._TEMPLATE.split("function updateMappingControls() {", 1)[1].split(
            "function showRepositoryCheck()", 1
        )[0]
        show_check = dashboard._TEMPLATE.split("function showRepositoryCheck() {", 1)[1].split(
            '$("setup-repo").addEventListener', 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "repository check assertions did not complete"));
let repoCheck = null;
let setupCheck = 0;
let settingsObservation = 3;
const currentRoot = "/repos-a";
const elements = {
  "setup-repo": {value: "projects/app"},
  "setup-status": {textContent: ""},
  "setup-check": {disabled: false},
  "setup-map-profile": {value: "team-a", focus() { this.focused = true; }},
  "setup-map-form": {hidden: true, dataset: {}},
  "setup-use": {hidden: true, disabled: true},
  "setup-map": {disabled: true, textContent: ""},
};
const $ = (id) => elements[id];
const DATA = {profiles: [{name: "team-a"}], settings_observation: 3, setup: {root: currentRoot}};
const GROUPED_ACTIONS = true;
let checkedRoot = currentRoot;
let deferInspection = false, resolveInspection;
async function inspectRepository() {
  if (deferInspection) return new Promise((resolve) => { resolveInspection = resolve; });
  return {valid: true, repository: "projects/app", canonical_path: "/root/projects/app",
    root: checkedRoot, mapping: null, profile: null, mapping_eligible: true,
    request_eligible: true,
    reason: "Choose a default reviewer."};
}
function resetSetupCheck() { setupCheck++; repoCheck = null; }
function reconcileRepositoryObservation(data) { data.observedAt = data.request_observation; }
const listeners = {};
elements["setup-repo-form"] = {addEventListener: (name, handler) => { listeners[name] = handler; }};
"""
        harness += "function updateMappingControls() {" + controls + "\n"
        harness += "function showRepositoryCheck() {" + show_check
        assertions = r"""
listeners.submit({preventDefault() {}}).then(async () => {
  assert.equal(repoCheck.repository, "projects/app");
  assert.equal(repoCheck.mapping_eligible, true);
  assert.equal(elements["setup-map-profile"].focused, true);
  assert.match(elements["setup-status"].textContent, /has no default reviewer/);
  assert.equal(elements["setup-map-profile"].value, "", "the real check clears an unselected reviewer");
  assert.equal(elements["setup-map"].disabled, true, "saving waits for a reviewer choice");
  elements["setup-map-profile"].value = "team-a";
  updateMappingControls();
  assert.equal(elements["setup-map"].disabled, false, "selecting a reviewer enables Save mapping");
  assert.equal(elements["setup-use"].disabled, false, "a checked checkout under the current root can be used");
  repoCheck.request_eligible = false;
  repoCheck.request_reason = "The checkout path cannot be represented.";
  showRepositoryCheck();
  assert.match(elements["setup-status"].textContent, /The checkout path cannot be represented/,
    "the setup status explains why a checkout cannot be used in a saved request");
  updateMappingControls();
  assert.equal(elements["setup-use"].disabled, true, "an unrepresentable checkout cannot start a saved request");
  repoCheck.request_eligible = true;
  repoCheck.stale = true;
  updateMappingControls();
  assert.equal(elements["setup-map"].disabled, true, "a stale checkout cannot be saved");
  updateMappingControls();
  assert.equal(elements["setup-use"].disabled, true, "a stale checkout cannot populate a new request");
  deferInspection = true;
  const pendingCheck = listeners.submit({preventDefault() {}});
  await Promise.resolve();
  DATA.setup.root = "/repos-b";
  resolveInspection({valid: true, repository: "projects/app", canonical_path: "/repos-b/projects/app",
    root: "/repos-b", mapping: null, profile: null, mapping_eligible: true, request_eligible: true});
  await pendingCheck;
  assert.equal(repoCheck.root, "/repos-b", "the response names the root it inspected");
  assert.equal(repoCheck.rootStale, true, "a poll cannot rebind an in-flight check to its new root");
  assert.equal(elements["setup-use"].disabled, true);
  completed = true;
}).catch((error) => { console.error(error); process.exitCode = 1; });
"""
        prefix = '$("setup-repo-form").addEventListener("submit", async (event) => {'
        result = subprocess.run(
            ["node", "-"],
            input=harness + prefix + handler + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to parse the dashboard JavaScript")
    def test_rendered_dashboard_javascript_parses(self) -> None:
        html = dashboard.render_html({}, served=True, nonce="test-nonce")
        script = html.split('<script nonce="test-nonce">', 1)[1].split("</script>", 1)[0]
        result = subprocess.run(
            ["node", "-e", 'new Function(require("node:fs").readFileSync(0, "utf8"))'],
            input=script,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        invalid = subprocess.run(
            ["node", "-e", 'new Function(require("node:fs").readFileSync(0, "utf8"))'],
            input="function (",
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn('pattern="[A-Za-z0-9_][A-Za-z0-9_\\-]*"', html)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_local_request_page_disables_base_and_displays_saved_head(self) -> None:
        scope = (
            "function syncGroupScope()"
            + dashboard._TEMPLATE.split("function syncGroupScope()", 1)[1].split(
                '$("group-local").addEventListener', 1
            )[0]
        )
        card = (
            "function renderSavedRequest("
            + dashboard._TEMPLATE.split("function renderSavedRequest(", 1)[1].split("function updateAttemptRow", 1)[0]
        )
        harness = r"""
const assert = require("node:assert/strict");
const GROUPED_ACTIONS = false;
const elements = {"group-base": {value: "main"}, "group-local": {checked: true}, "group-untracked": {checked: true}};
const $ = id => elements[id];
function node(_tag, _class, textContent) {
  return {textContent, dataset: {}, children: [], append(...children) {this.children.push(...children);},
    setAttribute() {}};
}
const isOutstanding = () => false;
"""
        assertions = r"""
syncGroupScope();
assert.equal(elements["group-base"].disabled, true);
assert.equal(elements["group-base"].required, false);
assert.equal(elements["group-untracked"].disabled, false);
elements["group-local"].checked = false;
syncGroupScope();
assert.equal(elements["group-base"].disabled, false);
assert.equal(elements["group-base"].required, true);
assert.equal(elements["group-base"].value, "main");
assert.equal(elements["group-untracked"].checked, false);
const record = {id: "req-test", repository: "example/repo", base: "old-base", head: "saved-head", runs: []};
const revisions = request => renderSavedRequest(request).children[0].children[2].textContent;
assert.equal(revisions({...record, local: true}), "Saved HEAD saved-head");
assert.equal(revisions({...record, local: false}), "Saved base old-base · Saved HEAD saved-head");
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + scope + card + assertions,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_editing_a_request_draft_invalidates_an_in_flight_response(self) -> None:
        submit_code = dashboard._TEMPLATE.split("function invalidateGroupDraft(event)", 1)[1].split(
            '$("group-status").addEventListener', 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "request draft assertions did not complete"));
let resolveApi;
let refreshCount = 0;
let groupDraftId = 0, groupDraftRoot = "/repos", exactCheckoutDraft = null;
const listeners = {};
const elements = {
  "group-form": {addEventListener: (name, handler) => { listeners[name] = handler; }},
  "group-submit": {disabled: false},
  "group-profiles": {querySelector: () => ({focus() {}})},
  "group-status": {textContent: "", replaceChildren() {}},
  "group-repo": {
    value: "projects/first ",
    addEventListener: (name, handler) => { listeners["repo-" + name] = handler; },
  },
  "group-base": {value: "main"},
  "group-local": {checked: true},
  "group-untracked": {checked: false},
  "group-wait": {checked: false},
};
const $ = (id) => elements[id];
const DATA = {profiles: [{name: "team-a"}]};
function selectedReviewers() { return ["team-a"]; }
function updateReviewerSelection() {}
function requestLink() { return {}; }
let sentBody;
function api(_path, body) { sentBody = body; return new Promise((resolve) => { resolveApi = resolve; }); }
async function refresh() { refreshCount++; }
"""
        assertions = r"""
const longRepository = "~team/" + "x".repeat(1400);
const longCanonicalPath = "/root/" + longRepository;
elements["group-repo"].value = longCanonicalPath;
exactCheckoutDraft = {input: longCanonicalPath, canonicalPath: longCanonicalPath,
  expectedRepository: longRepository};
listeners.change();
assert.equal(exactCheckoutDraft.input, longCanonicalPath, "reviewer changes preserve an exact checkout");
const pending = listeners.submit({preventDefault() {}});
assert.equal(JSON.parse(JSON.stringify(sentBody)).base, undefined, "local edits omit the base from the payload");
assert.equal(sentBody.exact_repo, true, "the request retains the exact checkout selection");
assert.equal(sentBody.repo, "./" + longRepository, "the request preserves literal-tilde checkout semantics");
assert.equal(sentBody.expected_checkout, longCanonicalPath);
assert.equal("expected_repository" in sentBody, false, "the repository key is sent only once");
assert.ok(
  Buffer.byteLength(JSON.stringify(sentBody)) < MAX_BODY_BYTES,
  "the exact-check request stays within the body limit",
);
assert.equal(elements["group-status"].textContent, "Saving request…");
elements["group-repo"].value = "projects/second";
listeners["repo-input"]();
assert.equal(exactCheckoutDraft, null, "editing the repository clears the generated exact selection");
elements["group-wait"].checked = true;
listeners.input();
listeners.change();
resolveApi({request: {id: "saved-first"}});
pending.then(() => {
  assert.equal(elements["group-repo"].value, "projects/second");
  assert.equal(elements["group-wait"].checked, true);
  assert.equal(elements["group-status"].textContent,
    "Earlier draft saved as saved-first; current draft is unchanged.");
  assert.equal(refreshCount, 1, "successful requests still refresh history");
  completed = true;
}).catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness
            + "let groupSubmitting = false; function invalidateGroupDraft(event)"
            + submit_code
            + f"const MAX_BODY_BYTES = {dashboard.MAX_BODY_BYTES};\n"
            + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_earlier_draft_worker_failure_identifies_its_saved_request(self) -> None:
        submit_code = dashboard._TEMPLATE.split("function invalidateGroupDraft(event)", 1)[1].split(
            '$("group-status").addEventListener', 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "earlier draft assertions did not complete"));
let rejectApi;
let groupDraftId = 1, groupDraftRoot = "/repos", groupSubmitting = false;
let exactCheckoutDraft = null;
const status = {textContent: "", replaceChildren(...children) { this.children = children; }};
const elements = {
  "group-form": {addEventListener(_name, handler) { if (_name === "submit") this.submit = handler; }},
  "group-submit": {disabled: false},
  "group-profiles": {querySelector: () => ({focus() {}})},
  "group-status": status,
  "group-repo": {value: "projects/first", addEventListener() {}},
  "group-base": {value: "main"},
  "group-local": {checked: false},
  "group-untracked": {checked: false},
  "group-wait": {checked: false},
};
const $ = (id) => elements[id];
const DATA = {profiles: [{name: "team-a"}]};
function selectedReviewers() { return ["team-a"]; }
function api() { return new Promise((_resolve, reject) => { rejectApi = reject; }); }
function requestLink(label, _kind, id) { return {label, id}; }
function updateReviewerSelection() {}
async function refresh() { return true; }
const document = {createTextNode(text) { return {text};}};
const form = elements["group-form"];
"""
        assertions = r"""
(async () => {
  const pending = form.submit({preventDefault() {}});
  groupDraftId = 2;
  rejectApi(Object.assign(new Error("worker launch failed"), {savedRequestId: "saved-first"}));
  await pending;
  assert.equal(status.children[0].label, "Open earlier saved request saved-first");
  assert.equal(status.children[0].id, "saved-first");
  assert.match(status.children[1].text, /Earlier draft was saved, but its review worker could not launch/);
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "function invalidateGroupDraft(event)" + submit_code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_report_reader_stays_attached_across_repeated_request_updates(self) -> None:
        update_code = dashboard._TEMPLATE.split("function updateAttemptRow", 1)[1].split(
            "function updateSavedRequestCard", 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
function attach(row, child) { child.parent = row; row.childNodes.push(child); }
function child(name, className = "") {
  return {name, className, parent: null, remove() {
    if (this.parent) this.parent.childNodes = this.parent.childNodes.filter((item) => item !== this);
    this.parent = null;
  }};
}
function makeRow(children, reportAvailable) {
  const row = {childNodes: [], dataset: {reportAvailable: String(reportAvailable)},
    querySelector(selector) {
      return selector === ".report-reader"
        ? this.childNodes.find((item) => item.className === "report-reader") || null
        : null;
    },
    insertBefore(item, reference) {
      item.remove();
      item.parent = this;
      const index = reference ? this.childNodes.indexOf(reference) : -1;
      if (index < 0) this.childNodes.push(item); else this.childNodes.splice(index, 0, item);
    },
    append(item) { this.insertBefore(item, null); }};
  for (const item of children) attach(row, item);
  return row;
}
const reader = child("open report", "report-reader");
reader.text = "Original findings";
const current = makeRow([child("old controls"), reader], true);
const reportReaders = new Map([["run-1", reader]]);
let readersCreated = 0;
function originalReport(run) {
  let existing = reportReaders.get(run.id);
  if (!existing) {
    existing = child("reloaded report " + ++readersCreated, "report-reader");
    reportReaders.set(run.id, existing);
  }
  return existing;
}
"""
        assertions = r"""
const run = {id: "run-1", result: {has_report: true}};
for (let poll = 0; poll < 2; poll++) {
  const fresh = makeRow([child("new controls")], true);
  updateAttemptRow(current, fresh, run);
  assert.strictEqual(current.querySelector(".report-reader"), reader);
  assert.equal(reader.parent, current);
  assert.equal(reader.text, "Original findings");
}
updateAttemptRow(current, makeRow([child("unavailable")], false), run);
assert.equal(reportReaders.has(run.id), false, "detaching an unavailable report evicts its cached reader");
updateAttemptRow(current, makeRow([child("restored")], true), run);
const restoredReader = current.querySelector(".report-reader");
assert.notStrictEqual(restoredReader, reader, "a restored report gets a fresh reader");
assert.equal(restoredReader.name, "reloaded report 1");
assert.strictEqual(reportReaders.get(run.id), restoredReader);
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "function updateAttemptRow" + update_code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_post_action_refresh_waits_for_a_get_after_the_action(self) -> None:
        refresh_code = dashboard._TEMPLATE.split("let refreshInFlight = null;", 1)[1].split("if (SERVED)", 1)[0]
        harness = r"""
const assert = require("node:assert/strict");
let completed = false;
process.on("exit", () => assert.equal(completed, true, "post-action refresh assertions did not complete"));
let resolveFirst;
let resolveSecond;
let calls = 0;
let DATA = {};
let runPage = 0, runPageChosen = false, runChoices = 0;
const historyQuery = () => "page=0", historyAnchor = () => "";
const withKnownDetails = (data) => data;
const dot = {classList: {add() {}, remove() {}}};
const mode = {textContent: ""};
const $ = (id) => id === "mode-dot" ? dot : mode;
function renderAll() {}
let settingsObservation = 0;
let settingsRefreshGeneration = 0;
function fetch() {
  calls++;
  if (calls === 1) return new Promise((resolve) => { resolveFirst = resolve; });
  return new Promise((resolve) => { resolveSecond = resolve; });
}
"""
        assertions = r"""
const initial = refresh();
let actionSettled = false;
const postAction = refresh({afterAction: true}).then((value) => { actionSettled = true; return value; });
resolveFirst({ok: true, json: async () => ({history: {page: 0}})});
setImmediate(() => (async () => {
  assert.equal(calls, 2, "the second GET starts after the first GET completes");
  assert.equal(actionSettled, false, "the action waiter stays pending during the second GET");
  resolveSecond({ok: true, json: async () => ({history: {page: 0}})});
  const [initialOk, actionOk] = await Promise.all([initial, postAction]);
  assert.equal(initialOk, true);
  assert.equal(actionOk, true);
  assert.equal(calls, 2, "the action waits for a GET after it was registered");
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; }));
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "let refreshInFlight = null;" + refresh_code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_suggestions_do_not_override_an_explicit_profile_choice(self) -> None:
        html = dashboard.render_html({}, served=True, nonce="test-nonce")
        self.assertIn("if (data.profile && explicitProfile === null) {", html)
        self.assertIn('generation !== suggestGeneration || repo !== $("start-repo").value', html)
        self.assertIn('$("start-profile").addEventListener("change"', html)

    def test_transient_missing_logs_and_reports_are_retried(self) -> None:
        html = dashboard.render_html({}, served=True, nonce="test-nonce")
        self.assertIn('if (data.status === "starting") {', html)
        self.assertIn("for (let attempt = 0; attempt < 5; attempt++) {", html)

    def test_grouped_finished_log_keeps_the_retained_log_visible(self) -> None:
        html = dashboard.render_html({}, served=True, nonce="test-nonce")
        self.assertIn("if (panel.keepLog) {", html)
        self.assertIn('openLog(run, "Run " + run, true);', html)
        self.assertIn("No retained log is available for this attempt.", html)

    def test_dashboard_preserves_focus_and_exposes_mobile_history_labels(self) -> None:
        html = dashboard.render_html({}, served=True, nonce="test-nonce")
        self.assertIn("if (!saved || (currentId && currentId !== saved[1])) reportReaders.clear();", html)
        self.assertIn("function focusIdentity(target)", html)
        self.assertIn("target.matches('summary[data-evidence-run]')", html)
        self.assertIn("const expandedEvidence = new Set();", html)
        self.assertIn("details.open = true;", html)
        self.assertIn("replacement.focus({ preventScroll: true });", html)
        self.assertIn("restoreRenderedFocus(focus);", html)
        self.assertIn('LOG = { id, title, offset: 0, text: "", timer: null, ended: true, opener };', html)
        self.assertIn('$("logs-close").focus();', html)
        self.assertIn('repository.dataset.label = "Repository";', html)
        self.assertIn("td::before{content:attr(data-label)", html)
        self.assertIn('th.setAttribute("aria-sort", SORT.dir === 1 ? "ascending" : "descending")', html)

    def test_the_page_waits_for_the_runner_to_accept_a_start(self) -> None:
        html = dashboard.render_html({}, served=True, nonce="test-nonce")
        self.assertIn('fetch("/api/launch/" + encodeURIComponent(id)', html)
        self.assertIn('if (data.status === "refused") {', html)

    def test_fmt_dt_with_no_time(self) -> None:
        import datetime

        self.assertEqual(dashboard.fmt_dt(None, datetime.UTC), "")


class DetachTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "the POSIX branch; Windows uses creation flags")
    def test_a_posix_runner_gets_its_own_session(self) -> None:
        self.assertEqual(dashboard._detach_kwargs(), {"start_new_session": True})


class LaunchPollingTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_transient_launch_poll_failure_retries_only_the_get_request(self) -> None:
        launch_code = dashboard._TEMPLATE.split("async function launchOutcome", 1)[1].split("function fillRepos", 1)[0]
        harness = """
const assert = require("node:assert/strict");
const messages = [];
let starts = 0, polls = 0;
let completed = false;
process.on("exit", () => assert.equal(completed, true, "launch assertions did not complete"));
const act = (message) => messages.push(message);
const checkedRepository = null;
let suggestGeneration = 0;
const DATA = {setup: {root: "/repos"}};
const refresh = () => new Promise(() => {});
const setTimeout = (callback) => callback();
const api = async (url, body) => {
  assert.equal(url, "/api/start");
  assert.equal(body.expected_root, "/repos", "Start is bound to the root shown on the page");
  starts++;
  return { launch: "test-launch" };
};
const fetch = async (url) => {
  assert.equal(url, "/api/launch/test-launch");
  polls++;
  if (polls === 1) throw new Error("connection lost");
  if (polls === 2) return { ok: false, status: 503 };
  if (polls === 3) return { ok: true, json: async () => { throw new Error("invalid JSON"); } };
  return { ok: true, json: async () => ({ status: "accepted" }) };
};
"""
        assertions = """
startReview("projects/example").then(() => {
  assert.equal(starts, 1);
  assert.equal(polls, 4);
  assert.equal(messages.at(-1), "Started projects/example. It appears under Active now.");
  completed = true;
}).catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "async function launchOutcome" + launch_code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class DashboardOverviewTests(unittest.TestCase):
    def test_settings_path_inspection_errors_are_actionable(self) -> None:
        path = Path("config.toml")
        with (
            mock.patch.object(Path, "stat", side_effect=PermissionError("permission denied")),
            self.assertRaisesRegex(ConfigError, "settings path cannot be inspected"),
        ):
            dashboard._settings_file_ready(path)
        with (
            mock.patch.object(Path, "stat", side_effect=FileNotFoundError),
            mock.patch.object(Path, "lstat", side_effect=PermissionError("permission denied")),
            self.assertRaisesRegex(ConfigError, "settings path cannot be inspected"),
        ):
            dashboard._settings_file_ready(path)
        with (
            mock.patch.object(Path, "stat", side_effect=FileNotFoundError),
            mock.patch.object(Path, "lstat", return_value=mock.Mock()),
            self.assertRaisesRegex(ConfigError, "settings path is not a regular file"),
        ):
            dashboard._settings_file_ready(path)

    def test_startup_with_a_directory_settings_path_keeps_degraded_dashboard_data(self) -> None:
        ws = Workspace(self)
        config = ws.config()
        config_path = ws.base / "config.toml-directory"
        config_path.mkdir()
        fallback = Config(config_path, config.root, config.profiles, config.repos)
        srv = Server(self, ws, config=fallback)
        data = json.loads(srv.request("GET", "/api/data")[1])
        self.assertIn("not a regular file", data["settings_error"])
        self.assertEqual(data["setup"]["root"], str(config.root))

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_group_draft_root_changes_only_for_repository_input_events(self) -> None:
        code = dashboard._TEMPLATE.split("function invalidateGroupDraft(event)", 1)[1].split(
            '$("group-form").addEventListener("input"', 1
        )[0]
        harness = r"""
const assert = require("node:assert/strict");
const DATA = {setup: {root: "/root-a"}};
let groupDraftRoot = "/root-a", groupDraftId = 0, groupSubmitting = false;
const elements = {"group-status": {textContent: ""}};
const $ = (id) => elements[id];
"""
        assertions = (
            r"""
const invalidateGroupDraft = function invalidateGroupDraft(event)"""
            + code
            + r"""
DATA.setup.root = "/root-b";
invalidateGroupDraft({type: "change", target: {id: "group-repo"}});
assert.equal(groupDraftRoot, "/root-a", "blur does not rebind the draft to the latest root");
invalidateGroupDraft({type: "input", target: {id: "group-repo"}});
assert.equal(groupDraftRoot, "/root-b", "typing a repository under the new root captures it");
"""
        )
        result = subprocess.run(
            ["node", "-"], input=harness + assertions, text=True, capture_output=True, timeout=NODE_TIMEOUT, check=False
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_history_filter_clears_a_profile_removed_from_visible_options(self) -> None:
        code = dashboard._TEMPLATE.split("function fillFilters()", 1)[1].split("function focusIdentity", 1)[0]
        harness = r"""
const assert = require("node:assert/strict");
const filters = {profile: "team-a"}, asked = [];
const showRuns = (page) => asked.push([page, filters.profile]);
const DATA = {profiles: [{name: "team-b"}]};
const Option = function (label, value) { return {label, value}; };
const select = {options: [{value: ""}, {value: "team-a"}], value: "team-a",
  remove(index) { this.options.splice(index, 1); }, add(option) { this.options.push(option); }};
const $ = () => select;
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "function fillFilters()" + code + "fillFilters();\nfillFilters();\n"
            'assert.equal(select.value, "");\n'
            'assert.deepEqual(asked, [[0, ""]], "the unfiltered history is asked for once");\n',
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_use_checkout_preserves_a_nonempty_request_draft_until_confirmed(self) -> None:
        code = dashboard._TEMPLATE.split("function newRequestDraftHasContent()", 1)[1].split('$("setup-use")', 1)[0]
        harness = r"""
const assert = require("node:assert/strict");
const elements = {
  "group-repo": {value: "projects/draft"}, "group-base": {value: "main"},
  "group-local": {checked: true}, "group-untracked": {checked: false},
  "group-wait": {checked: false},
  "group-status": {textContent: "draft status"},
};
const $ = (id) => elements[id];
let reviewers = ["team-a"];
const selectedReviewers = () => reviewers;
const groupReviewerDraft = new Set(["team-a"]);
const DATA = {setup: {root: "/repos"}};
let groupDraftRoot = "/repos";
let confirmations = 0, allowReplace = false, resets = 0, navigated = 0;
const window = {confirm() { confirmations++; return allowReplace; }};
const location = {hash: "#overview"};
const history = {pushState() { location.hash = "#group-form"; }};
function resetNewRequestDraft() { resets++; }
function noteNavigation() { navigated++; }
function renderLocation() {}
let exactCheckoutDraft;
"""
        assertions = r"""
assert.equal(setUpNewRequest("projects/line\nbreak", "/repos/projects/line\nbreak"), false);
assert.equal(confirmations, 0, "invalid checkouts are rejected before asking to replace a draft");
assert.equal(resets, 0, "an invalid checkout leaves the existing draft untouched");
assert.match(elements["group-status"].textContent, /line break/);
assert.equal(setUpNewRequest("projects/next", "/repos/projects/next"), false);
assert.equal(confirmations, 1);
assert.equal(resets, 0, "cancel leaves the unsaved draft in place");
allowReplace = true;
assert.equal(setUpNewRequest("projects/next", "/repos/projects/next"), true);
assert.equal(resets, 1, "confirmed replacement clears the previous draft");
assert.equal(elements["group-repo"].value, "/repos/projects/next");
assert.equal(navigated, 1);
elements["group-repo"].value = "";
elements["group-base"].value = "";
elements["group-local"].checked = false;
reviewers = [];
groupReviewerDraft.clear();
elements["group-wait"].checked = true;
allowReplace = false;
assert.equal(setUpNewRequest("projects/wait", "/repos/projects/wait"), false);
assert.equal(resets, 1, "Wait alone is retained until confirmed");
elements["group-wait"].checked = false;
groupReviewerDraft.add("team-a");
assert.equal(setUpNewRequest("projects/retained", "/repos/projects/retained"), false);
assert.equal(resets, 1, "a retained reviewer still protects the draft without rendered checkboxes");
groupReviewerDraft.clear();
allowReplace = true;
assert.equal(setUpNewRequest("projects/empty", "/repos/projects/empty"), true);
assert.equal(confirmations, 4, "an empty draft does not require confirmation");
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + "function newRequestDraftHasContent()" + code + assertions,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_overview_uses_recorded_results_and_only_flags_latest_attempt_per_reviewer(self) -> None:
        overview_code = dashboard._TEMPLATE.split("const ATTENTION_STATUSES", 1)[1].split("function renderGroups", 1)[0]
        search_binding = next(
            line for line in dashboard._TEMPLATE.splitlines() if '$("group-search").addEventListener("input",' in line
        )
        assertions = """
const assert = require("node:assert/strict");
const $ = () => ({ addEventListener: (_, handler) => handler({ type: "input" }) });
function renderGroups(requests = []) {
  assert.ok(Array.isArray(requests));
}
function providerName(run) { return run.provider; }
const run = (id, profile, status) => ({ id, profile, status, provider: "coderabbit" });
const queued = { request_id: "queued", profile: "team-a", status: "waiting", queue_position: 2 };
const [request] = dashboardRequests({
  live: [queued, { request_id: "refused", status: "running" }],
  attempts: {
    partial: { request_id: "partial", result: "interrupted", has_report: true },
    reuse: { request_id: "reuse", result: "reused" },
    blocked: { request_id: "blocked", result: "blocked" },
  },
  requests: [{
    id: "req-1",
    repository: "projects/demo",
    runs: [
      run("old", "team-a", "failure"),
      run("queued", "team-a", "running"),
      run("partial", "team-b", "incomplete"),
      run("refused", "team-c", "refused"),
      run("reuse", "team-d", "complete"),
      run("blocked", "team-e", "failure"),
      run("skipped", "team-f", "skipped"),
    ],
  }],
});
assert.deepEqual(request.runs.map((run) => run.status),
  ["failure", "waiting", "incomplete", "refused", "reused", "blocked", "skipped"]);
assert.deepEqual(attentionRuns(request.runs).map((run) => run.id), ["partial", "refused", "blocked"]);
assert.equal(request.runs[2].result.has_report, true);
assert.equal(queueLabel(request.runs[1].live), "Waiting on team-a · Approx. position 2");
assert.equal(attemptLabel(request.runs[2].status), "Incomplete");
assert.equal(attemptLabel("constructor"), "Unknown");
assert.equal(matchesRequest(request, "success"), false);
request.runs[0].result = { result: "success" };
assert.equal(matchesRequest(request, "success"), true, "recorded success search");
request.runs[1].result = { result: "rate_limited" };
assert.equal(matchesRequest(request, "rate_limited"), true, "recorded rate limit search");
assert.equal(request.runs[2].result.result.includes("incomplete"), false,
  "the recorded result must not carry the term");
assert.equal(matchesRequest(request, "incomplete"), true, "status label search");
assert.deepEqual(dashboardRequests({ live: [] }), []);
"""
        result = subprocess.run(
            ["node", "-"],
            input="const ATTENTION_STATUSES" + overview_code + assertions + search_binding,
            text=True,
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


NODE_DOM = r"""
const assert = require("node:assert/strict");
class Element {
  constructor(tag) {
    this.tag = tag; this.children = []; this.dataset = {}; this.attrs = {}; this.textContent = ""; this.className = "";
    const el = this;
    this.classList = {add(name) { el.className = (el.className + " " + name).trim(); },
      toggle(name, on) { const parts = el.className.split(" ").filter((part) => part && part !== name);
        if (on) parts.push(name); el.className = parts.join(" "); },
      contains(name) { return el.className.split(" ").includes(name); }};
  }
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  setAttribute(key, value) { this.attrs[key] = String(value); }
  getAttribute(key) { return Object.hasOwn(this.attrs, key) ? this.attrs[key] : null; }
  removeAttribute(key) { delete this.attrs[key]; }
  addEventListener(type, handler) { this["on" + type] = handler; }
  get all() { return [this, ...this.children.flatMap((child) => child.all || [])]; }
  text() { return this.all.map((item) => item.textContent).join(" "); }
}
function node(tag, cls, text) {
  const el = new Element(tag);
  if (cls) el.className = cls;
  if (text !== undefined && text !== null) el.textContent = String(text);
  return el;
}
"""


HISTORY_DOM = (
    NODE_DOM
    + r"""
const elements = {};
const $ = id => elements[id] ??= node("div");
const document = {createElement: node, querySelectorAll: () => [], activeElement: null};
Element.prototype.focus = function() { document.activeElement = this; };
const body = $("runs");
body.contains = el => body.all.includes(el);
body.querySelectorAll = () => body.all.filter(el => el.tag === "details");
const filters = {q: "", profile: "", result: ""};
let SERVED = true, LOG = null;
const run = i => ({request_id: "run-" + i, started: i, repository: "repo", branch: "topic-" + i,
  profile: i % 2 ? "team-a" : "team-b", result: i % 2 ? "success" : "failure", has_report: true,
  report_inline: true, report_path: "report-" + i, evidence: {usage_summary: "<sample>", replay_args: []}});
"""
)


class OverviewLayoutTests(unittest.TestCase):
    """The redesigned overview: rail navigation, quota meters, list states, and truncation."""

    def node(self, script: str) -> None:
        result = subprocess.run(
            ["node", "-"], input=script, text=True, capture_output=True, timeout=NODE_TIMEOUT, check=False
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def section(self, start: str, end: str) -> str:
        return start + dashboard._TEMPLATE.split(start, 1)[1].split(end, 1)[0]

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_finish_notifications_require_consent_and_do_not_expose_run_details(self) -> None:
        self.node(
            self.section("let notifyEnabled", "function performRefresh")
            + r"""
const assert = require("node:assert/strict");
const controls = {hidden: true}, button = {setAttribute(k,v) {this[k] = v;}}, status = {};
const $ = id => ({"notify-controls":controls, notify:button, "notify-status":status})[id];
const titles = [];
setupNotifications();
assert(controls.hidden);
global.Notification = class {
  static permission = "denied";
  static async requestPermission() { return this.permission; }
  constructor(...args) { titles.push(args); }
};
setupNotifications();
assert(!controls.hidden);
(async () => {
  notifyFinished(2);
  await button.onclick();
  assert.match(status.textContent, /Blocked/);
  Notification.permission = "granted";
  notifyFinished(1);
  assert.deepEqual(titles, []);
  await button.onclick();
  assert.equal(button["aria-pressed"], "true");
  notifyFinished(0);
  notifyFinished(1);
  notifyFinished(3);
  await button.onclick();
  notifyFinished(1);
  assert.deepEqual(titles, [["Fluffle review finished"], ["3 Fluffle reviews finished"]]);
  await button.onclick();
  Notification.permission = "denied";
  notifyFinished(1);
  assert.equal(button["aria-pressed"], "false");
  Notification.requestPermission = () => {throw Error("unavailable");};
  await button.onclick();
  assert(!button.disabled);
  assert.match(status.textContent, /unavailable/);
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
        )

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_refresh_notifies_only_for_newly_recorded_runs(self) -> None:
        self.node(
            self.section("function withKnownDetails", "function refresh({afterAction")
            + r"""
const assert = require("node:assert/strict");
const element = {setAttribute() {}, classList: {add() {}, remove() {}}};
const $ = () => element;
let DATA = {summary: {total: 4}}, settingsObservation = 0, settingsRefreshGeneration = 0;
let runChoices = 0, runPage = 1, runPageChosen = false;
const historyAnchor = () => null, historyQuery = () => "", renderAll = () => {};
const titles = [];
global.Notification = class {
  static permission = "granted";
  constructor(title) { titles.push(title); }
};
let answer;
global.fetch = async () => answer;
async function poll(total, ok = true) {
  // The page and filters show one run of a longer history; only the overall total may count.
  answer = {ok, status: 500, json: async () => ({summary: {total}, runs: [{}], history: {page: 1, total: 1}})};
  refreshRequested = true;
  await performRefresh();
  await new Promise(setImmediate);
}
(async () => {
  await poll(5);
  assert.deepEqual(titles, []);
  setNotifications(true, "");
  await poll(5);
  assert.deepEqual(titles, []);
  await poll(6);
  await poll(8, false);
  await poll(8);
  await poll(8);
  assert.deepEqual(titles, ["Fluffle review finished", "2 Fluffle reviews finished"]);
})().catch(err => { console.error(err); process.exitCode = 1; });
"""
        )

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_a_snapshot_pages_filters_and_sorts_its_history(self) -> None:
        self.assertIn(f"const RUN_PAGE_SIZE = {dashboard.RUN_PAGE_SIZE};", dashboard._TEMPLATE)
        harness = (
            HISTORY_DOM
            + r"""
const DATA = {runs: Array.from({length: 53}, (_, i) => run(i))};
"""
        )
        code = (
            self.section("function pill(result)", "function fmtElapsed")
            + self.section("function filteredRuns(", "function fillFilters")
            + self.section("const SORT =", "// A history entry")
            + self.section("function restoreFocus(panel)", "// While the panel")
        )
        assertions = r"""
const next = $("runs-next"), prev = $("runs-prev");
const first = () => body.children[0].dataset.run;
const details = () => body.querySelectorAll()[0];
renderRuns();
assert.equal(body.children.length, 25);
assert.equal(first(), "run-52");
assert.equal($("count").textContent, "1–25 of 53 finished");
assert(prev.disabled && !next.disabled);
next.focus();
next.onclick();
details().open = true;
renderRuns();
assert.equal(first(), "run-27");
assert(details().open);
next.onclick();
assert.equal(body.children.length, 3);
assert.equal($("run-page").textContent, "Page 3 of 3");
assert(next.disabled && document.activeElement === prev);
prev.onclick();
assert(details().open);
details().open = false;
const last = body.children.at(-1);
const summary = last.all.find(el => el.tag === "summary");
summary.closest = () => last;
summary.focus();
next.focus();
next.onclick();
prev.onclick();
assert(!details().open);
setSort("started");
assert.equal(first(), "run-0");
next.onclick();
$("f-profile").onchange({target: {value: "team-a"}});
assert.equal($("count").textContent, "1–25 of 26 matching · 53 finished");
next.onclick();
$("f-result").onchange({target: {value: "success"}});
assert.equal(first(), "run-1");
next.onclick();
$("f-q").oninput({target: {value: "TOPIC-51"}});
assert.equal(first(), "run-51");
assert($("run-pages").hidden);
assert.equal(body.all.find(el => el.tag === "summary").textContent, "<sample>");
assert.equal(body.all.find(el => el.dataset.repo).id, "rerun-run-51");
SERVED = false;
renderRuns();
assert.equal(body.all.find(el => el.tag === "a").href, "report-51");
$("f-q").oninput({target: {value: ""}});
next.onclick();
DATA.runs = [run(1)];
renderRuns();
assert.equal(first(), "run-1");
DATA.runs = [run(2)];
renderRuns();
assert.match(body.text(), /No runs match/);
DATA.runs = [];
renderRuns();
assert.match(body.text(), /No finished reviews/);

// Keep disclosures across filters.
filters.profile = filters.result = "";
DATA.runs = [run(1)];
renderRuns();
details().open = true;
$("f-q").oninput({target: {value: "no matches"}});
$("f-q").oninput({target: {value: ""}});
assert(details().open);
"""
        self.node(harness + code + assertions)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_a_live_page_asks_the_server_for_the_history_it_shows(self) -> None:
        harness = (
            HISTORY_DOM
            + r"""
const answer = (rows, page, pages = 3) => ({profiles: [], runs: rows.map(run),
  history: {page, pages, start: page * 25, matching: 53, total: 53}});
let DATA = answer([52], 0);
let settingsObservation = 0, settingsRefreshGeneration = 0, saved = null, pending;
const asked = [];
const savedLocation = () => saved;
const renderAll = () => renderRuns();
const fetch = (url) => {
  asked.push(new URLSearchParams(url.split("?")[1]));
  return new Promise(done => { pending = done; });
};
const reply = async (data) => {
  pending({ok: true, json: async () => data});
  await new Promise(done => setImmediate(done));
};
"""
        )
        code = (
            self.section("function pill(result)", "function fmtElapsed")
            + self.section("function filteredRuns(", "function fillFilters")
            + self.section("const SORT =", "// A history entry")
            + self.section("function restoreFocus(panel)", "// While the panel")
            + self.section("function withKnownDetails(", "if (SERVED)")
        )
        assertions = r"""
(async () => {
  const next = $("runs-next"), last = () => Object.fromEntries(asked.at(-1));
  renderRuns();
  assert.equal($("count").textContent, "1–1 of 53 finished");
  next.onclick();
  assert.deepEqual(last(), {page: "1", sort: "started", dir: "desc", profile: "", result: "", q: ""});
  await reply(answer([27], 1));
  assert.equal($("run-page").textContent, "Page 2 of 3");

  // A poll keeps a focused row in view, and the page follows it.
  const row = body.children[0];
  row.closest = () => row;
  row.focus();
  refresh();
  assert.equal(last().anchor, "run-27");
  await reply(answer([27], 2));
  assert.equal(runPage, 2);

  // The page follows the answer even when focus has left the row meanwhile.
  body.children[0].closest = () => body.children[0];
  body.children[0].focus();
  refresh();
  $("f-q").focus();
  await reply(answer([27], 1));
  assert.equal(runPage, 1);

  // An answer that would remove the row focused meanwhile is asked for again, and the action still gets its answer.
  await (refresh(), reply(answer([30, 29], 0)));
  for (const item of body.children) item.closest = () => item;
  const [newest, older] = body.children;
  older.focus();
  let settled = false;
  refresh({afterAction: true}).then(() => { settled = true; });
  assert.equal(last().anchor, "run-29");
  newest.focus();
  await reply(answer([29], 1));
  assert.deepEqual([body.children[0].dataset.run, last().anchor, settled], ["run-30", "run-30", false]);
  await reply(answer([31, 30], 0));
  assert.deepEqual([body.children[1].dataset.run, runPage, settled], ["run-30", 0, true]);
  for (const item of body.children) item.closest = () => item;
  body.children[1].focus();
  let answered = false;
  refresh({afterAction: true}).then(() => { answered = true; });
  body.children[0].focus();
  await reply(answer([29], 1));
  const requests = asked.length;
  await reply(answer([28], 1));
  assert.deepEqual([asked.length, answered, body.children[0].dataset.run], [requests, true, "run-28"],
    "a run that left the history is asked for once");
  $("f-q").focus();

  // An open report keeps its opener in view instead of the focused row.
  LOG = {id: "run-9", opener: {id: "report-legacy-run-9"}};
  assert.equal(new URLSearchParams(historyQuery()).get("anchor"), "run-9");
  $("count").isConnected = true;
  document.getElementById = () => null;
  restoreFocus(LOG);
  assert.equal(document.activeElement, $("count"), "a vanished opener returns focus to the count");
  LOG = null;

  // An answer to an older question does not move the page that was asked for since.
  refresh();
  $("f-q").oninput({target: {value: "topic"}});
  await reply(answer([27], 2));
  assert.equal(runPage, 0);
  assert.equal(last().q, "topic");
  assert(!("anchor" in last()), "a chosen page is not overruled");
  await reply(answer([5], 0, 1));
  assert.equal(body.children[0].dataset.run, "run-5");

  // Typing something and clearing it again is a new question, though the filters look the same.
  refresh();
  $("f-q").oninput({target: {value: "x"}});
  $("f-q").oninput({target: {value: "topic"}});
  await reply(answer([27], 2));
  assert.deepEqual([runPage, last().page], [0, "0"]);
  assert.equal(body.children[0].dataset.run, "run-5", "runs for the older question are not shown");
  await reply(answer([5], 0, 1));

  setSort("exit");
  assert.deepEqual([last().sort, last().dir], ["exit", "asc"]);
  await reply(answer([5], 0, 1));
  saved = ["#request", "req-1"];
  refresh();
  assert.equal(last().request, "req-1");
  await reply(answer([5], 0, 1));
  saved = ["#request"];
  refresh();
  assert.equal(last().request, "");
  await reply(answer([5], 0, 1));

  // An answer that was asked for from another request keeps the details of the one that is open.
  const attempts = (b) => ({...answer([5], 0, 1), attempts: {b, c: {request_id: "c", result: "success"}}});
  refresh();
  await reply(attempts({request_id: "b", result: "failure", has_report: true, report_inline: true}));
  refresh();
  await reply(attempts({request_id: "b", result: "success"}));
  assert.deepEqual(DATA.attempts, {
    b: {request_id: "b", result: "success", has_report: true, report_inline: true},
    c: {request_id: "c", result: "success"},
  });
  refresh();
  await reply(attempts({request_id: "b", result: "success", has_report: false}));
  assert.equal(DATA.attempts.b.has_report, false, "fresh details win");
  completed = true;
})().catch((error) => { console.error(error); process.exitCode = 1; });
let completed = false;
process.on("exit", () => assert(completed));
"""
        self.node(harness + code + assertions)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_opening_a_saved_request_asks_for_its_details(self) -> None:
        start = dashboard._TEMPLATE.rsplit("renderAll();\nmarkNav();", 1)[1].split("</script>", 1)[0]
        self.node(
            NODE_DOM
            + r"""
let refreshes = 0, hash = "#request/req-1", shown = null, LOG = null;
const SERVED = true, elements = {};
const $ = (id) => elements[id] ??= node("div");
const location = {get hash() { return hash; }};
$("groups").querySelector = () => shown && {dataset: {request: shown}};
$("back-to-requests").scrollIntoView = $("back-to-requests").focus = () => {};
$("saved-request-title").scrollIntoView = $("saved-request-title").focus = () => {};
$("group-search").scrollIntoView = $("group-search").focus = () => {};
const noteNavigation = () => {}, markNav = () => {}, syncSettingsErrors = () => {}, renderGroups = () => {};
const reportReaders = new Map(), refresh = () => { refreshes++; };
"""
            + self.section("function savedLocation(", "function renderGroups(")
            + self.section("function renderLocation(", "let navigationGeneration")
            + r"""
renderLocation();
assert.equal(refreshes, 1, "opened from another view");
shown = "req-1";
renderLocation();
assert.equal(refreshes, 1, "already open");
hash = "#group-panel";
renderLocation();
assert.equal(refreshes, 1, "no request is open");
hash = "#request/req-1";
"""
            + start
            + r"""
assert.equal(refreshes, 2, "the page was loaded on a request that is already drawn");
"""
        )

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_setup_shows_the_usage_of_the_last_run(self) -> None:
        self.node(
            NODE_DOM
            + r"""
const policy = node("p"), $ = () => policy;
const DATA = {review_policy: "Checks on.", last_usage: "Time 60 s"};
"""
            + self.section("const lastUsage =", '  $("setup-root-form")')
            + r"""
assert.equal(policy.textContent, "Checks on. Last run: Time 60 s");
"""
        )

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_an_attempt_without_its_details_says_that_they_are_loading(self) -> None:
        code = self.section("function renderAttempt(", "const reportReaders")
        self.node(
            NODE_DOM
            + r"""
const SERVED = true, GROUPED_ACTIONS = false;
const reviewerLabel = () => "team-a", attemptPill = () => node("span"), isOutstanding = () => false;
const groupButton = () => node("button"), evidenceOpenSelection = new Set();
const reportCell = () => { const cell = node("td"); cell.querySelector = () => null; return cell; };
"""
            + code
            + r"""
const text = (result) => renderAttempt({id: "req-1"}, {id: "run-1", status: "failure", result}, new Set()).text();
assert.match(text({result: "failure"}), /Loading attempt details/);
assert.match(text({result: "failure", has_report: false}), /No original report saved/);
"""
        )

    def test_page_shell_has_rail_navigation_and_no_prototype_artifacts(self) -> None:
        html = dashboard.render_html({}, served=True, nonce="test-nonce")
        for fragment in (
            '<nav class="rail" id="rail" aria-label="Main">',
            '<a href="#overview" id="nav-overview">Overview</a>',
            '<a href="#group-form" id="nav-new" hidden>New request</a>',
            '<a href="#group-panel" id="nav-history">History</a>',
            '<a href="#setup-panel" id="setup-link" hidden>Profiles</a>',
            'aria-expanded="false" aria-controls="nav-links">Menu</button>',
            '<a class="skip-link" id="skip-link" href="#main">Skip to content</a>',
            '<h2 id="active-heading">Active now</h2>',
            '<h2 id="attention-heading">Needs attention</h2>',
            '<h2 id="recent-heading">Recent requests</h2>',
            '<h2 id="quota-heading">Quota this hour</h2>',
            "Fluffle never switches a review to another profile.",
            '<span class="pill-mode" id="mode" role="status">',
            ":focus-visible{outline:3px solid var(--accent)",
            "button,a.btn,select,input:not([type=checkbox]),summary{min-height:44px}",
            "@media (prefers-color-scheme: dark)",
            ".report-reader pre{max-height:55vh;overflow:auto",
            'th[data-dir="1"]::after{content:" \\25B2"}',
        ):
            self.assertIn(fragment, html)
        lowered = html.lower()
        for banned in ("prototype", "sample data", "mock write log", "alice-example", "team-b-example"):
            self.assertNotIn(banned, lowered)
        self.assertLess(html.index('id="overview"'), html.index('id="setup-panel"'))
        self.assertLess(html.index("</main>\n</div>"), html.index('<aside class="logs-aside"'))

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_quota_meter_shows_free_slots_target_reached_and_sign_in_state(self) -> None:
        code = self.section("function quotaMeter(p) {", "function filteredRuns(")
        harness = (
            NODE_DOM
            + r"""
const elements = {profiles: new Element("div")};
const $ = (id) => elements[id];
function providerName() { return "CodeRabbit"; }
function attemptPill(status, count) { return node("span", "pill " + status, count + " " + status); }
let DATA = {profiles: []};
"""
        )
        assertions = r"""
renderProfiles();
assert.equal(elements.profiles.children[0].textContent, "No profiles configured.");
DATA = {profiles: [
  {name: "alice-example", provider: "coderabbit", limit: 5, used: 2, running: 1, next_slot: null,
   repos: ["projects/app"]},
  {name: "bob-example", provider: "coderabbit", limit: 3, used: 3, running: 0, next_slot: "2026-01-01 14:42:00 UTC",
   repos: []},
  {name: "carol-example", provider: "coderabbit", limit: 20, used: 21, running: 0, next_slot: null,
   repos: ["a", "b"]},
  {name: "dave-example", provider: "coderabbit", limit: 0, used: 0, running: 0, next_slot: null, repos: []},
]};
signInState.set("bob-example", false);
signInState.set("alice-example", true);
renderProfiles();
const [free, full, over, empty] = elements.profiles.children;
const meter = (row) => row.children[1].children[0];
assert.equal(meter(free).className, "segs");
assert.equal(meter(free).children.filter((slot) => slot.className === "on").length, 2);
assert.equal(meter(free).attrs["aria-label"], "2 of 5 used this hour");
assert.equal(meter(free).attrs.role, "img");
assert.match(free.text(), /3 of 5 free/);
assert.match(free.text(), /1 running/);
assert.match(free.text(), /Signed in/);
assert.match(free.text(), /1 repository mapped/);
assert.equal(meter(full).className, "segs full");
assert.equal(full.children[1].children[1].className, "small quota-text full");
assert.match(full.text(), /At hourly target · next slot 2026-01-01 14:42:00 UTC/);
assert.match(full.text(), /Sign-in not confirmed/);
assert.match(full.text(), /No repositories mapped/);
assert.equal(meter(over).className, "bar");
assert.equal(meter(over).children[0].className, "bar-fill full p100");
assert.match(over.text(), /At hourly target \(21 of 20 used\)/);
assert.match(over.text(), /2 repositories mapped/);
assert.doesNotMatch(over.text(), /Signed in|Sign-in/);
assert.equal(meter(empty).className, "bar");
assert.equal(meter(empty).children[0].className, "bar-fill full p0");
assert.equal(free.children[0].title, "CodeRabbit · alice-example");
"""
        self.node(harness + code + assertions)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_request_lists_truncate_long_names_and_offer_review_options(self) -> None:
        code = self.section("function renderRequestList(id, requests, empty) {", "function tickElapsed()")
        link = self.section("function requestLink(", "function renderLive(")
        harness = (
            NODE_DOM
            + r"""
const elements = {attention: new Element("ul"), recent: new Element("ul")};
const $ = (id) => elements[id];
function attemptPill(status, count = 1) { return node("span", "pill", (count > 1 ? count + " " : "") + status); }
function reviewerLabel(run) { return "CodeRabbit · " + run.profile; }
function attemptLabel(status) { return status; }
"""
        )
        assertions = r"""
const long = "worktrees/" + "very-long-repository-name-".repeat(6);
renderRequestList("recent", [], "No saved requests yet.");
assert.equal(elements.recent.children[0].className, "empty-row");
assert.equal(elements.recent.children[0].textContent, "No saved requests yet.");
const request = {id: "req-1", repository: long, runs: [
  {id: "run-1", profile: "alice-example", status: "failure"},
  {id: "run-2", profile: "bob-example", status: "failure"},
]};
renderRequestList("recent", [request], "No saved requests yet.");
const recent = elements.recent.children[0];
assert.equal(recent.className, "overview-row");
const [identity, outcomes] = recent.children;
assert.equal(identity.children[0].className, "request-link truncate");
assert.equal(identity.children[0].title, long);
assert.equal(identity.children[0].dataset.openRequest, "req-1");
assert.equal(identity.children[1].className, "request-id truncate");
assert.equal(identity.children[1].textContent, "req-1");
assert.equal(outcomes.children[0].textContent, "2 failure");
renderRequestList("attention", [request], "No requests need attention.");
const attention = elements.attention.children[0];
const [summary, options] = attention.children;
assert.equal(summary.children[0].className, "truncate");
assert.equal(summary.children[0].title, long);
assert.equal(options.textContent, "Review options");
assert.equal(options.className, "btn");
assert.equal(options.id, "attention-options-req-1");
assert.equal(options.dataset.openRequest, "req-1");
assert.equal(options.attrs["aria-label"], "Review options for " + long);
const reviewerLinks = summary.children[1].children.map((outcome) => outcome.children[1]);
assert.deepEqual(reviewerLinks.map((item) => item.dataset.openRun), ["run-1", "run-2"]);
"""
        self.node(harness + link + code + assertions)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_active_list_shows_an_empty_state_and_truncated_repository(self) -> None:
        code = self.section("function renderLive(attempts) {", "function renderOverview")
        harness = (
            NODE_DOM
            + r"""
const elements = {live: new Element("ul"), "live-count": new Element("span")};
const $ = (id) => elements[id];
let DATA = {live: []};
const SERVED = true;
function attemptPill(status) { return node("span", "pill", status); }
function reviewerLabel(run) { return run.profile; }
function requestLink(label, source, request, run) {
  const link = node("button", "request-link", label); link.dataset.openRequest = request; return link;
}
function queueLabel(run) { return "Approx. position " + run.queue_position; }
function fmtElapsed() { return "00:01"; }
function clientNow() { return 2; }
"""
        )
        assertions = r"""
renderLive(new Map());
assert.equal(elements["live-count"].textContent, "No running or queued reviews");
assert.equal(elements.live.children.length, 1);
assert.equal(elements.live.children[0].textContent, "Nothing is running or queued.");
DATA = {live: [
  {request_id: "run-1", profile: "alice-example", repository: "projects/app", status: "running", started_epoch: 1},
  {request_id: "run-2", profile: "bob-example", repository: "projects/other", status: "waiting", started_epoch: 1,
   queue_position: 2, grouped_request_id: "req-2"},
]};
renderLive(new Map());
assert.equal(elements["live-count"].textContent, "1 running · 1 queued");
const [running, waiting] = elements.live.children;
assert.equal(running.children[0].children[1].className, "truncate");
assert.equal(running.children[0].children[1].title, "projects/app");
assert.equal(waiting.children[0].children[1].className, "request-link truncate");
assert.equal(waiting.children[0].children[1].title, "projects/other");
assert.equal(waiting.children[1].children[1].dataset.stop, "run-2");
"""
        self.node(harness + code + assertions)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_rail_marks_the_current_view_and_the_phone_menu_toggles(self) -> None:
        code = self.section("const NAV_ROUTES", "function renderLocation()")
        harness = (
            NODE_DOM
            + r"""
const ids = ["nav-overview", "nav-new", "nav-history", "setup-link"];
const links = ids.map((id) => { const link = node("a"); link.id = id; link.closest = () => link; return link; });
const elements = {"nav-toggle": new Element("button"), rail: new Element("nav"), "nav-links": new Element("div")};
elements["nav-toggle"].setAttribute("aria-expanded", "false");
const $ = (id) => elements[id];
const document = {querySelectorAll: () => links};
const location = {hash: ""};
const current = () => links.filter((link) => link.attrs["aria-current"] === "page").map((link) => link.id);
"""
        )
        assertions = r"""
markNav();
assert.deepEqual(current(), ["nav-overview"]);
markNav("#group-form");
assert.deepEqual(current(), ["nav-new"]);
markNav("#request/req-1/run-1");
assert.deepEqual(current(), ["nav-history"]);
markNav("#setup-panel");
assert.deepEqual(current(), ["setup-link"]);
markNav("#overview");
assert.deepEqual(current(), ["nav-overview"]);
elements["nav-toggle"].onclick();
assert.equal(elements["nav-toggle"].attrs["aria-expanded"], "true");
assert.equal(elements.rail.className, "open");
elements["nav-links"].onclick({target: {closest: () => null}});
assert.equal(elements.rail.className, "open", "a click outside a link keeps the menu open");
elements["nav-links"].onclick({target: links[2]});
assert.equal(elements["nav-toggle"].attrs["aria-expanded"], "false");
assert.equal(elements.rail.className, "");
"""
        self.node(harness + code + assertions)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_skip_link_focuses_main_without_changing_the_route(self) -> None:
        code = self.section('$("skip-link").addEventListener("click"', '$("overview").addEventListener("click"')
        harness = (
            NODE_DOM
            + r"""
const elements = {"skip-link": new Element("a"), main: new Element("main")};
const calls = [];
elements.main.focus = (options) => calls.push(["focus", options]);
elements.main.scrollIntoView = (options) => calls.push(["scroll", options]);
const $ = (id) => elements[id];
const location = {hash: "#request/req-1"};
"""
        )
        assertions = r"""
let prevented = false;
elements["skip-link"].onclick({preventDefault() { prevented = true; }});
assert.equal(prevented, true, "the link does not navigate to #main");
assert.equal(location.hash, "#request/req-1", "the saved request route is kept");
assert.deepEqual(calls, [["focus", {preventScroll: true}], ["scroll", {block: "start"}]]);
"""
        self.node(harness + code + assertions)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_expanded_repository_list_stays_open_across_refreshes(self) -> None:
        code = self.section("function quotaMeter(p) {", "function filteredRuns(")
        identity = self.section("function focusIdentity(target) {", "function restoreRenderedFocus")
        harness = (
            NODE_DOM
            + r"""
const elements = {profiles: new Element("div")};
const $ = (id) => elements[id];
const CSS = {escape: (value) => value};
function providerName() { return "CodeRabbit"; }
function attemptPill(status, count) { return node("span", "pill " + status, count + " " + status); }
const profile = (name) => ({name, provider: "coderabbit", limit: 5, used: 0, running: 0, next_slot: null,
  repos: ["projects/app"]});
let DATA = {profiles: [profile("alice-example"), profile("bob-example")]};
const disclosure = (name) => elements.profiles.children.find((row) => row.children[0].textContent === name)
  .children[2].children[1];
"""
        )
        assertions = r"""
renderProfiles();
assert.equal(disclosure("alice-example").open, false, "repository lists start closed");
disclosure("alice-example").open = true;
disclosure("alice-example").ontoggle();
renderProfiles();
assert.equal(disclosure("alice-example").open, true, "an expanded list stays open after a refresh");
assert.equal(disclosure("bob-example").open, false);
DATA = {profiles: [profile("alice-example"), profile("bob-example"), profile("carol-example")]};
renderProfiles();
assert.equal(disclosure("alice-example").open, true);
assert.equal(disclosure("carol-example").open, false, "a new profile's list starts closed");
disclosure("alice-example").open = false;
disclosure("alice-example").ontoggle();
renderProfiles();
assert.equal(disclosure("alice-example").open, false, "a collapsed list stays closed");
disclosure("bob-example").open = true;
disclosure("bob-example").ontoggle();
DATA = {profiles: [profile("alice-example")]};
renderProfiles();
DATA = {profiles: [profile("alice-example"), profile("bob-example")]};
renderProfiles();
assert.equal(disclosure("bob-example").open, false, "a profile that returns starts closed");
const summary = disclosure("alice-example").children[0];
assert.equal(summary.dataset.profileRepos, "alice-example");
summary.matches = (selector) => selector === "summary[data-profile-repos]";
assert.equal(focusIdentity(summary), 'summary[data-profile-repos="alice-example"]');
"""
        self.node(harness + code + identity + assertions)

    def test_sign_in_check_updates_the_quota_panel(self) -> None:
        handler = dashboard._TEMPLATE.split('$("setup-auth-check").addEventListener("click"', 1)[1].split(
            "async function saveSetup", 1
        )[0]
        self.assertIn("signInState.set(profile, Boolean(result.signed_in));\n    renderProfiles();", handler)
        html = dashboard.render_html({}, served=False)
        self.assertIn('"Read-only snapshot"', html)
        self.assertIn('$("nav-new").hidden = $("new-request").hidden;', html)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_grouped_stop_results_report_intent_confirmation_and_current_status(self) -> None:
        helpers = dashboard._TEMPLATE.split("function stopAttemptMessage", 1)[1].split(
            "async function launchOutcome", 1
        )[0]
        stop = dashboard._TEMPLATE.split("async function stopReview(id, groupedRequest)", 1)[1].split(
            "function stopAttemptMessage", 1
        )[0]
        script = (
            r"""
const assert = require("node:assert/strict");
let liveStatus = "";
const $ = () => ({set textContent(value) { liveStatus = value; }});
let response;
async function api() { return response; }
async function refresh() {}
"""
            + "function stopAttemptMessage"
            + helpers
        )
        script += "async function stopReview(id, groupedRequest)" + stop
        script += r"""
(async () => {
  response = {"run-1": {stop_requested: true, docker_confirmed: false, status: "running"}};
  await stopReview("run-1", "request-1");
  assert.equal(liveStatus,
    "Run run-1. Stop requested. Docker has not confirmed the stop. Current status is running.");
  response = {ok: true, attempt: {stop_requested: false, docker_confirmed: null, status: "complete"}};
  await stopReview("run-1");
  assert.equal(liveStatus, "Run run-1. Current status is complete.");
  assert.equal(stopResultsMessage({
    "run-1": {stop_requested: true, docker_confirmed: true, status: "stopped"},
    "run-2": {stop_requested: true, docker_confirmed: null, status: "stopped"},
    "run-3": {stop_requested: false, docker_confirmed: null, status: "failure"},
    "run-4": {stop_requested: true, docker_confirmed: null, status: "running"},
  }), "Run run-1. Stop requested. Docker confirmed the stop. Current status is stopped. " +
    "Run run-2. Stop requested. The attempt stopped before Docker started. " +
    "Run run-3. Current status is failure. " +
    "Run run-4. Stop requested. The local review is stopping. Current status is running.");
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-"], input=script, text=True, capture_output=True, timeout=NODE_TIMEOUT, check=False
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class HistoryPagingTests(unittest.TestCase):
    """The server filters, sorts and pages finished standalone runs."""

    def setUp(self) -> None:
        self.ws = Workspace(self)

    def add_runs(self, count: int, **columns) -> None:
        with self.ws.state.runs_csv.open("a", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, RUNS_HEADER, restval="")
            if stream.tell() == 0:
                writer.writeheader()
            for index in range(count):
                stamp = f"2026-01-{index // 1440 + 1:02}T{index // 60 % 24:02}:{index % 60:02}:00Z"
                row = {
                    "request_id": f"run-{index}",
                    "started_at_utc": stamp,
                    "profile": "team-a" if index % 2 else "team-b",
                    "repository": "projects/app",
                    "branch": f"Topic-{index}",
                    "exit_code": str(index),
                    "result": "success" if index % 2 else "failure",
                }
                writer.writerow(row | {key: value(index) for key, value in columns.items()})

    def view(self, query: str = "") -> dict:
        view = dashboard.HistoryView.from_query(parse_qs(query))
        return dashboard.collect(self.ws.config(), self.ws.state, UTC, view=view)

    def ids(self, query: str = "") -> list[str]:
        return [run["request_id"].removeprefix("run-") for run in self.view(query)["runs"]]

    def test_pages_are_newest_first_and_clamped(self) -> None:
        self.add_runs(53)
        data = self.view()
        self.assertEqual(data["history"], {"page": 0, "pages": 3, "start": 0, "matching": 53, "total": 53})
        self.assertEqual(self.ids(), [str(index) for index in range(52, 27, -1)])
        self.assertEqual(self.ids("page=2"), ["2", "1", "0"])
        for query, page in (("page=99", 2), ("page=-1", 0), ("page=x", 0), ("page=" + "9" * 5000, 0)):
            with self.subTest(query=query[:9]):
                self.assertEqual(self.view(query)["history"]["page"], page)

    def test_an_empty_history_has_one_empty_page(self) -> None:
        data = self.view("page=3&anchor=run-1")
        self.assertEqual(data["history"], {"page": 0, "pages": 1, "start": 0, "matching": 0, "total": 0})
        self.assertEqual((data["runs"], data["last_usage"]), ([], None))

    def test_filters_and_search_cover_the_whole_history(self) -> None:
        self.add_runs(53)
        self.assertEqual(self.ids("q=+TOPIC-1+&profile=team-b")[-1], "10")
        self.assertEqual(self.view("profile=team-a&result=success")["history"]["matching"], 26)
        self.assertEqual(self.view("profile=team-a&result=failure")["history"]["matching"], 0)
        self.assertEqual(
            self.view("q=run-7")["history"], {"page": 0, "pages": 1, "start": 0, "matching": 1, "total": 53}
        )

    def test_sorting_is_numeric_or_ignores_case_and_keeps_newest_first_on_ties(self) -> None:
        self.add_runs(4, exit_code=lambda i: ("10", "9", "", "-1")[i], branch=lambda i: ("b", "A", "a", "B")[i])
        self.assertEqual(self.ids("sort=exit&dir=asc"), ["2", "3", "1", "0"])
        self.assertEqual(self.ids("sort=exit&dir=desc"), ["0", "1", "3", "2"])
        self.assertEqual(self.ids("sort=branch&dir=asc"), ["2", "1", "3", "0"])
        self.assertEqual(self.ids("sort=branch&dir=desc"), ["3", "0", "2", "1"])
        self.assertEqual(self.ids("sort=unknown"), ["3", "2", "1", "0"])

    def test_the_page_follows_the_run_to_keep_in_view(self) -> None:
        self.add_runs(53)
        self.assertEqual(self.view("anchor=run-0")["history"]["page"], 2)
        self.assertEqual(self.view("page=1&anchor=run-gone")["history"]["page"], 1)

    def test_only_the_open_request_gets_its_attempts_in_full(self) -> None:
        self.add_runs(3)
        requests = [
            {"id": "req-1", "runs": [{"id": "run-0", "status": "failure"}]},
            {"id": "req-2", "runs": [{"id": "run-1", "status": "complete"}, {"id": "run-new", "status": "pending"}]},
        ]
        with mock.patch.object(dashboard, "request_metadata", return_value=requests):
            data = self.view("request=req-2")
            snapshot = dashboard.collect(self.ws.config(), self.ws.state, UTC)
        self.assertEqual([run["request_id"] for run in data["runs"]], ["run-2"])
        self.assertEqual(data["attempts"]["run-0"], {"request_id": "run-0", "result": "failure"})
        self.assertIs(data["attempts"]["run-1"]["has_report"], False)
        self.assertEqual(set(data["attempts"]), {"run-0", "run-1"})
        self.assertEqual(data["summary"]["total"], 3)
        self.assertNotIn("history", snapshot)
        self.assertIs(snapshot["attempts"]["run-0"]["has_report"], False)

    def test_a_line_cut_short_in_the_index_does_not_stop_the_page(self) -> None:
        self.add_runs(1)
        with self.ws.state.runs_csv.open("a", encoding="utf-8") as stream:
            stream.write("run-cut,2026-02-01T00:00:00Z\n")
        self.assertEqual(self.ids(), ["cut", "0"])
        self.assertEqual(self.ids("q=run-cut"), ["cut"])
        run = self.view()["runs"][0]
        self.assertEqual({run[key] for key in ("repository", "branch", "result", "exit_code", "report_path")}, {""})
        # The cut can also fall inside a character.
        with self.ws.state.runs_csv.open("ab") as stream:
            stream.write("run-half,2026-02-02T00:00:00Z,,team-a,projects/é".encode()[:-1])
        self.assertEqual(self.ids(), ["half", "cut", "0"])
        self.assertEqual(self.ws.state.find_run("run-half")["profile"], "team-a")

    def test_a_run_saved_after_a_line_that_was_cut_short_is_kept(self) -> None:
        for cut in (
            "run-cut,2026-02-01T00:00:00Z,,team-a,projects/a",
            'run-cut,2026-02-01T00:00:00Z,,team-a,"projects/a, ',
        ):
            with self.subTest(cut=cut):
                self.ws.state.runs_csv.unlink(missing_ok=True)
                self.add_runs(1)
                with self.ws.state.runs_csv.open("a", encoding="utf-8", newline="") as stream:
                    stream.write(cut)
                for name in ("next", "last"):
                    self.ws.state.append_run({"request_id": f"run-{name}", "started_at_utc": "2026-02-02T00:00:00Z"})
                self.assertEqual(self.ids(), ["last", "next", "cut", "0"])
                self.assertEqual(self.ws.state.runs_csv.read_bytes().count(b"\n"), 5)

    def test_a_header_that_was_cut_short_is_written_again(self) -> None:
        self.add_runs(0)
        header = self.ws.state.runs_csv.read_bytes()
        for length in range(len(header) + 1):
            with self.subTest(length=length):
                self.ws.state.runs_csv.write_bytes(header[:length])
                self.ws.state.append_run({"request_id": "run-next", "result": "success"})
                self.assertTrue(self.ws.state.runs_csv.read_bytes().startswith(header))
                self.assertEqual([row["result"] for row in self.ws.state.read_runs()], ["success"])
                self.assertIsNotNone(self.ws.state.find_run("run-next"))

    def test_damage_that_an_earlier_version_left_does_not_hide_new_runs(self) -> None:
        cut = 'run-cut,2026-02-01T00:00:00Z,,team-a,"projects/a, '
        for name, damage in (
            ("open quote", cut + "run-lost,2026-02-01T00:00:00Z,,,,,,,\r\n"),
            # The quote of a later run ends the open one, so the number of quotes is odd but none is open.
            (
                "closed by a later run",
                cut + 'run-lost,2026-02-01T00:00:00Z,,team-a,"projects/b, c",main,,0,success\r\n',
            ),
            ("closed later, then cut", cut + 'run-lost,2026-02-01T00:00:00Z,,team-a,"projects/b, c",main'),
            ("cut after a quoted value", cut + 'c"'),
            ("longer than the default CSV limit", cut + "x" * 200_000 + "\r\n"),
        ):
            with self.subTest(name=name):
                self.ws.state.runs_csv.unlink(missing_ok=True)
                self.add_runs(1)
                with self.ws.state.runs_csv.open("a", encoding="utf-8", newline="") as stream:
                    stream.write(damage)
                for run in ("next", "last"):
                    self.ws.state.append_run({"request_id": f"run-{run}", "started_at_utc": "2026-02-02T00:00:00Z"})
                self.assertEqual(self.ids()[:2], ["last", "next"])
                self.assertIn("cut", self.ids())

    def test_a_refresh_with_5000_runs_reads_one_page_and_answers_within_a_second(self) -> None:
        self.add_runs(5000)
        self.ws.state.write_evidence("run-4999", {"usage_summary": "Time 60 s"})
        srv = Server(self, self.ws)
        with mock.patch.object(self.ws.state, "read_evidence", wraps=self.ws.state.read_evidence) as read_evidence:
            started = time.monotonic()
            status, body = srv.request("GET", "/api/data?page=3&q=topic")
            elapsed = time.monotonic() - started
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["history"], {"page": 3, "pages": 200, "start": 75, "matching": 5000, "total": 5000})
        self.assertEqual(data["last_usage"], "Time 60 s")
        self.assertEqual(read_evidence.call_count, dashboard.RUN_PAGE_SIZE + 1)
        self.assertLess(len(body), 50_000)
        self.assertLess(elapsed, 1)


class PrunedArtifactTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)

    def test_history_and_report_endpoint_say_what_was_pruned(self) -> None:
        state = self.ws.state
        report = state.review_dir("team-a") / "run-old.txt"
        state.append_run({"request_id": "run-old", "profile": "team-a", "output_path": str(report)})
        state.append_run({"request_id": "run-kept", "profile": "team-a", "output_path": str(report)})
        state.record_pruned({"run-old": ["report", "evidence"]}, "2026-01-01T00:00:00Z")
        srv = Server(self, self.ws)
        status, body = srv.request("GET", "/api/data")
        self.assertEqual(status, 200)
        runs = {row["request_id"]: row for row in json.loads(body)["runs"]}
        self.assertEqual(runs["run-old"]["pruned"], ["evidence", "report"])
        self.assertEqual(runs["run-kept"]["pruned"], [])
        self.assertEqual(srv.request("GET", "/report/run-old"), (404, b"report was pruned"))
        self.assertEqual(srv.request("GET", "/report/run-kept"), (404, b"report not available"))

    def test_api_refuses_retry_and_add_for_expired_input(self) -> None:
        repo = self.ws.root / "projects/app"
        shutil.rmtree(repo / ".git")
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.email", "alice@example.com")
        git(repo, "config", "user.name", "alice-example")
        (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "base")
        manager = grouped_review.GroupedReviews(self.ws.config(), self.ws.state, None, self.ws.base)
        request, runs = manager.store.create_with_runs(repo, "projects/app", base="HEAD", profiles=["team-a"])
        manager.store.update_run(request["id"], runs[0]["id"], status="complete", docker_cleanup_confirmed=True)
        with file_lock(manager.store.lock):
            manager.store.expire_input(request["id"], "2026-01-01T00:00:00Z")
        srv = Server(self, self.ws, command_prefix=["python3"], grouped=manager)
        for path, payload in (
            (f"/api/requests/{request['id']}/retry/{runs[0]['id']}", {}),
            (f"/api/requests/{request['id']}/add", {"profile": "team-b"}),
        ):
            with self.subTest(path=path):
                status, body = srv.post(path, payload)
                self.assertEqual(status, 400)
                self.assertIn("expired and was pruned", json.loads(body)["error"])
        status, body = srv.request("GET", "/api/requests")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["requests"][0]["input_expired_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(len(manager.store.runs(request["id"])), 1)

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the dashboard JavaScript")
    def test_page_shows_input_expired_and_disables_retry_and_add(self) -> None:
        template = dashboard._TEMPLATE
        code = "\n".join(
            [
                "function reportCell("
                + template.split("function reportCell(", 1)[1].split("function actionCell(", 1)[0],
                "function groupButton("
                + template.split("function groupButton(", 1)[1].split("const PROVIDER_NAMES", 1)[0],
                "function renderAttempt("
                + template.split("function renderAttempt(", 1)[1].split("const reportReaders = new Map();", 1)[0],
                "function renderSavedRequest("
                + template.split("function renderSavedRequest(", 1)[1].split("function updateAttemptRow", 1)[0],
            ]
        )
        harness = r"""
const assert = require("node:assert/strict");
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.dataset = {}; this.options = []; }
  append(...items) { this.children.push(...items); }
  add(option) { this.options.push(option); }
  setAttribute() {}
  querySelector(tag) { return this.children.find((child) => child.tag === tag) || null; }
  get childElementCount() { return this.children.length; }
}
class Option { constructor(text, value) { this.text = text; this.value = value; } }
function node(tag, cls, text) { const el = new Element(tag); el.className = cls; el.textContent = text; return el; }
function walk(el) {
  return [el, ...(el.children || []).flatMap((child) => child instanceof Element ? walk(child) : [])];
}
function reviewerLabel(run) { return run.profile; }
function attemptPill(status) { return node("span", "", status); }
function isOutstanding(run) { return ["pending", "running"].includes(run.status); }
function requestLink() { return node("a", "", ""); }
function providerName() { return "CodeRabbit"; }
const reportReaders = new Map(), expandedEvidence = new Set(), evidenceOpenSelection = new Set();
const pendingLatestChecks = new Set(), groupProfileSelection = new Map(), groupActionMessages = new Map();
const DATA = {profiles: [{name: "team-a"}, {name: "team-b"}]};
const GROUPED_ACTIONS = true, SERVED = true;
"""
        assertions = r"""
const result = {request_id: "run-1", profile: "team-a", repository: "app", has_report: false,
  pruned: ["evidence", "report"]};
const run = {id: "run-1", profile: "team-a", status: "complete", retryable: true, result};
const request = {id: "req-1", repository: "app", head: "abc", base: "def", runs: [run]};
const fresh = walk(renderSavedRequest(request));
assert(fresh.some((el) => el.textContent === "Retry saved attempt" && !el.disabled));
assert(fresh.some((el) => el.textContent === "Add reviewer to saved change"));
assert(!fresh.some((el) => String(el.textContent).startsWith("Input expired")));
const local = {...run, provider: "pr-agent", profile: "local"};
const active = {id: "run-2", provider: "coderabbit", profile: "local", status: "running"};
const mixed = walk(renderSavedRequest({...request, runs: [local, active]}));
assert(mixed.some((el) => el.textContent === "Retry saved attempt" && !el.disabled));
const same = walk(renderSavedRequest({...request, runs: [local, {...active, provider: "pr-agent"}]}));
assert(same.some((el) => el.textContent === "Retry after active run" && el.disabled));
const expired = walk(renderSavedRequest({...request, input_expired_at: "2026-01-01T00:00:00Z"}));
const retry = expired.find((el) => el.textContent === "Retry unavailable: input expired");
assert(retry && retry.disabled, "Retry is disabled for expired input");
const add = expired.find((el) => el.textContent === "Add unavailable: input expired");
assert(add && add.disabled, "Add is disabled for expired input");
assert(!expired.some((el) => el.textContent === "Add reviewer to saved change"));
assert(expired.some((el) => String(el.textContent).startsWith("Input expired 2026-01-01T00:00:00Z")));
assert(expired.some((el) => el.textContent === "Original report was pruned."));
const cell = walk(reportCell(result));
assert(cell.some((el) => el.textContent === "Report pruned"));
assert(cell.some((el) => el.textContent === "Evidence pruned"));
const plain = walk(reportCell({...result, pruned: []}));
assert(plain.some((el) => el.textContent === "none"));
assert(!plain.some((el) => el.textContent === "Evidence pruned"));
const unsaved = walk(renderAttempt(request, {...run, result: {...result, pruned: []}}, new Set()));
assert(unsaved.some((el) => el.textContent === "No original report saved."));
"""
        result = subprocess.run(
            ["node", "-"],
            input=harness + code + assertions,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=NODE_TIMEOUT,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()

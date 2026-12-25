"""Dashboard data, HTML escaping, the loopback server, and the CLI surface."""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import UTC
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from fluffle import dashboard
from fluffle.cli import build_parser, main
from fluffle.config import parse_config
from fluffle.state import State, utc_iso
from tests.support import toml_settings


class DashboardFixture:
    def __init__(self, test: unittest.TestCase, repo_name: str = "projects/app") -> None:
        self._tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self._tmp.cleanup)
        # Resolved like _load resolves the state folder: on macOS the temp folder sits behind the /var symlink.
        self.base = Path(self._tmp.name).resolve()
        self.code = self.base / "code"
        self.code.mkdir()
        self.conf = self.base / "config.toml"
        self.conf.write_text(
            toml_settings(
                f"root {self.code}\nstate {self.base / '.fluffle'}\nprofile team-a 2\nrepo {repo_name} team-a\n"
            ),
            encoding="utf-8",
        )
        self.config = parse_config(self.conf)
        self.state = State(self.base / ".fluffle")
        self.state.ensure_profile("team-a")
        self.report_id = "20260101T000000Z-1-1"
        report = self.state.review_dir("team-a") / f"{self.report_id}.txt"
        report.write_text("Finding: <script>alert(1)</script>", encoding="utf-8")
        self.state.append_run(
            {
                "request_id": self.report_id,
                "started_at_utc": "2026-01-01T00:00:00Z",
                "finished_at_utc": "2026-01-01T00:01:00Z",
                "profile": "team-a",
                "repository": repo_name,
                "branch": "main",
                "output_path": f"data/team-a/{self.report_id}.txt",
                "exit_code": "0",
                "result": "success",
            }
        )
        self.state.append_run(
            {
                "request_id": "failed-run",
                "started_at_utc": "2026-01-01T01:00:00Z",
                "finished_at_utc": "2026-01-01T01:00:05Z",
                "profile": "team-a",
                "repository": repo_name,
                "branch": "dev",
                "output_path": "",
                "exit_code": "1",
                "result": "failure",
            }
        )


class DashboardDataTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = DashboardFixture(self)

    def test_collect_summarises_runs_and_quota(self) -> None:
        now = time.time()
        data = dashboard.collect(self.fx.config, self.fx.state, UTC, now)
        self.assertEqual(data["summary"]["total"], 2)
        self.assertEqual(data["summary"]["success"], 1)
        self.assertEqual(data["summary"]["failure"], 1)
        self.assertEqual(data["runs"][0]["request_id"], "failed-run")  # newest first
        self.assertTrue(data["runs"][1]["has_report"])
        self.assertEqual(data["profiles"][0]["limit"], 2)
        self.assertEqual(data["profiles"][0]["provider"], "coderabbit")

    def test_collect_contains_no_absolute_paths(self) -> None:
        data = dashboard.collect(self.fx.config, self.fx.state, UTC)
        blob = json.dumps(data)
        self.assertNotIn(str(self.fx.base), blob)

    def test_collect_marks_grouped_live_reviews_for_pinned_stop_routing(self) -> None:
        run_id = "run-123"
        self.fx.state.mark_running(
            run_id,
            {
                "profile": "team-a",
                "repository": "projects/app",
                "branch": "main",
                "started_at_utc": utc_iso(),
                "status": "running",
                "pid": os.getpid(),
            },
        )
        request = {"id": "req-123", "runs": [{"id": run_id, "status": "running"}]}
        with mock.patch.object(dashboard, "request_metadata", return_value=[request]):
            data = dashboard.collect(self.fx.config, self.fx.state, UTC)
        live = next(item for item in data["live"] if item["request_id"] == run_id)
        self.assertEqual(live["grouped_request_id"], "req-123")

    def test_html_escapes_data_that_could_break_out_of_the_script(self) -> None:
        hostile = DashboardFixture(self, repo_name="projects/x</script><b>boom")
        html = dashboard.render_html(dashboard.collect(hostile.config, hostile.state, UTC), served=False)
        self.assertNotIn("</script><b>boom", html)
        self.assertIn("\\u003c/script\\u003e", html)

    def test_snapshot_links_every_report_from_the_folder_it_is_written_to(self) -> None:
        snapshot = self.fx.state.root / "dashboard.html"
        for grouped in ([], [{"id": "req-1", "runs": [{"id": self.fx.report_id, "status": "complete"}]}]):
            with (
                self.subTest(grouped=bool(grouped)),
                mock.patch.object(dashboard, "request_metadata", return_value=grouped),
            ):
                data = dashboard.collect(self.fx.config, self.fx.state, UTC)
                rows = [*data["runs"], *data["attempts"].values()]
                (path,) = [row["report_path"] for row in rows if row["has_report"]]
                self.assertTrue((snapshot.parent / path).is_file())

    def test_snapshot_has_no_external_resources(self) -> None:
        html = dashboard.render_html(dashboard.collect(self.fx.config, self.fx.state, UTC), served=False)
        lowered = html.lower()
        self.assertNotIn("http://", lowered)
        self.assertNotIn("https://", lowered)
        self.assertNotIn("<img", lowered)


class ServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = DashboardFixture(self)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.server = dashboard.serve(self.fx.config, self.fx.state, UTC, self.port)
        self.token = self.server.dashboard_token
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._stop)

    def _stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def get(self, path: str, host: str | None = None) -> tuple[int, dict[str, str], bytes]:
        if path.split("?", 1)[0] in ("/", "/index.html") and "token=" not in path:
            path += ("&" if "?" in path else "?") + "token=" + self.token
        headers = {} if host is None else {"Host": host}
        if path.split("?", 1)[0] not in ("/", "/index.html"):
            headers["X-Fluffle-Token"] = self.token
        with contextlib.closing(HTTPConnection("127.0.0.1", self.port, timeout=5)) as client:
            client.connect()
            # Fit the full dashboard page in the loopback receive buffer on busy CI hosts.
            client.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512 * 1024)
            client.request("GET", path, headers=headers)
            with client.getresponse() as resp:
                return resp.status, dict(resp.headers), resp.read()

    def test_dashboard_page_has_security_headers(self) -> None:
        status, headers, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertIn(b"<title>Fluffle</title>", body)
        self.assertIn(b"<h1>Reviews</h1>", body)
        self.assertIn(b'<span class="brand">fluffle<i>.</i></span>', body)

    def test_api_returns_json(self) -> None:
        status, _, body = self.get("/api/data")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["summary"]["total"], 2)

    def test_report_is_served_as_plain_text(self) -> None:
        with mock.patch.object(State, "read_runs", side_effect=AssertionError("loaded full history")):
            status, headers, body = self.get(f"/report/{self.fx.report_id}")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("text/plain"))
        self.assertIn(b"alert(1)", body)

    def test_unknown_or_traversal_report_ids_are_not_found(self) -> None:
        for path in ["/report/..%2F..%2Fetc%2Fpasswd", "/report/nope", "/report/", "/missing"]:
            with self.subTest(path=path):
                status, _, _ = self.get(path)
                self.assertEqual(status, 404)

    def test_foreign_host_header_is_refused(self) -> None:
        status, _, _ = self.get("/api/data", host="evil.example:1234")
        self.assertEqual(status, 403)

    def test_live_log_is_returned_from_an_offset(self) -> None:
        request_id = "20261201T120000Z-1-1"
        log = self.fx.state.running_log(request_id)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_bytes(b"first line\nsecond line\n")

        status, _, body = self.get(f"/api/log/{request_id}?offset=0")
        self.assertEqual(status, 200)
        first = json.loads(body)
        self.assertEqual(first["text"], "first line\nsecond line\n")
        self.assertEqual(first["offset"], len(b"first line\nsecond line\n"))

        with log.open("ab") as handle:
            handle.write(b"third line\n")
        status, _, body = self.get(f"/api/log/{request_id}?offset={first['offset']}")
        self.assertEqual(json.loads(body)["text"], "third line\n")

    def test_waiting_review_returns_409_not_404(self) -> None:
        request_id = "20261201T120000Z-7-7"
        self.fx.state.mark_running(
            request_id,
            {
                "profile": "team-a",
                "repository": "r",
                "branch": "b",
                "started_at_utc": utc_iso(),
                "status": "waiting",
                "pid": os.getpid(),
            },
        )
        status, _, body = self.get(f"/api/log/{request_id}")
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body)["status"], "waiting")

    def test_log_is_gone_once_the_review_finishes(self) -> None:
        status, _, _ = self.get("/api/log/20261201T120000Z-9-9")
        self.assertEqual(status, 404)

    def test_log_rejects_traversal_ids(self) -> None:
        for path in ["/api/log/..%2F..%2Fetc%2Fpasswd", "/api/log/x"]:
            with self.subTest(path=path):
                status, _, _ = self.get(path)
                self.assertEqual(status, 404)


class ActionTests(unittest.TestCase):
    """The stop, start and run-again endpoints enforce the action header and repository config."""

    def setUp(self) -> None:
        self.fx = DashboardFixture(self)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.server = None
        repo_git = self.fx.code / "projects" / "app" / ".git"
        repo_git.mkdir(parents=True, exist_ok=True)  # a repository select_repo accepts

    def start_server(self, command_prefix: list[str] | None = None) -> None:
        self.server = dashboard.serve(self.fx.config, self.fx.state, UTC, self.port, command_prefix=command_prefix)
        self.token = self.server.dashboard_token
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()

        def stop() -> None:
            self.server.shutdown()
            self.server.server_close()

        self.addCleanup(stop)

    def post(self, path: str, body: dict | None = None, header: bool = True) -> tuple[int, dict]:
        req = urllib.request.Request(self.base + path, data=json.dumps(body or {}).encode(), method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("X-Fluffle-Token", self.token)
        req.add_header("Origin", self.base)
        req.add_header("Sec-Fetch-Site", "same-origin")
        if header:
            req.add_header("X-Fluffle", "1")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read() or b"{}")

    def test_post_without_the_action_header_is_refused(self) -> None:
        self.start_server()
        status, _ = self.post("/api/start", {"repo": "projects/app"}, header=False)
        self.assertEqual(status, 403)

    def test_unknown_repo_is_refused(self) -> None:
        self.start_server()
        status, body = self.post("/api/start", {"repo": "projects/not-mapped"})
        self.assertEqual(status, 400)
        self.assertIn("error", body)

    def test_start_launches_the_review_when_a_slot_is_free(self) -> None:
        from unittest import mock

        self.start_server(command_prefix=["python3", "-m", "fluffle"])
        with mock.patch.object(dashboard, "spawn", return_value="launch-1") as spawn:
            status, body = self.post("/api/start", {"repo": "projects/app"})
        self.assertEqual(status, 200, body)
        argv = spawn.call_args.args[0]
        self.assertEqual(argv[-3:-1], ["review", "--profile=team-a"])
        self.assertEqual(body["profile"], "team-a")
        self.assertEqual(Path(argv[-1]).resolve(), (self.fx.code / "projects" / "app").resolve())

    def test_unmapped_repo_needs_a_profile_and_is_then_accepted(self) -> None:
        from unittest import mock

        (self.fx.code / "projects" / "newrepo" / ".git").mkdir(parents=True)
        self.start_server(command_prefix=["python3", "-m", "fluffle"])
        status, body = self.post("/api/start", {"repo": "projects/newrepo"})
        self.assertEqual(status, 400)
        self.assertIn("--profile", body["error"])
        with mock.patch.object(dashboard, "spawn", return_value="launch-1") as spawn:
            status, body = self.post("/api/start", {"repo": "projects/newrepo", "profile": "team-a"})
        self.assertEqual(status, 200, body)
        argv = spawn.call_args.args[0]
        self.assertIn("--profile=team-a", argv)
        self.assertNotIn("--profile", argv)

    def test_absolute_path_inside_the_root_is_accepted(self) -> None:
        from unittest import mock

        self.start_server(command_prefix=["python3", "-m", "fluffle"])
        absolute = str(self.fx.code / "projects" / "app")
        with mock.patch.object(dashboard, "spawn", return_value="launch-1") as spawn:
            status, _ = self.post("/api/start", {"repo": absolute})
        self.assertEqual(status, 200)
        self.assertEqual(Path(spawn.call_args.args[0][-1]).resolve(), (self.fx.code / "projects" / "app").resolve())

    def test_path_outside_the_root_is_refused(self) -> None:
        self.start_server(command_prefix=["python3"])
        status, _ = self.post("/api/start", {"repo": "/etc"})
        self.assertEqual(status, 400)

    def test_stop_of_a_review_that_is_not_running_is_not_found(self) -> None:
        self.start_server()
        status, _ = self.post("/api/stop/20261201T120000Z-5-5")
        self.assertEqual(status, 404)

    def test_stop_stops_the_review_container(self) -> None:
        from unittest import mock

        self.start_server()
        request_id = "20261201T120000Z-6-6"
        self.fx.state.mark_running(
            request_id,
            {
                "profile": "team-a",
                "repository": "r",
                "branch": "b",
                "started_at_utc": utc_iso(),
                "status": "running",
                "pid": os.getpid(),
            },
        )
        with mock.patch.object(dashboard.docker, "stop_container") as stop:
            status, _ = self.post(f"/api/stop/{request_id}")
        self.assertEqual(status, 200)
        stop.assert_called_once_with(None, f"fluffle-{request_id}")


@unittest.skipIf(os.name == "nt", "directory symlinks need extra privileges on Windows")
class DefaultStateSymlinkTests(unittest.TestCase):
    """A default state path repointed between _load and the handler build must not move the baseline."""

    def test_repointed_default_state_symlink_refuses_refresh_and_keeps_history(self) -> None:
        fx = DashboardFixture(self)  # state A is base/.fluffle and holds one saved run
        state_b = fx.base / "state-b"
        State(state_b).ensure_profile("team-a")
        link = fx.base / "default-state"
        os.symlink(fx.state.root, link)
        conf = fx.base / "default.toml"
        conf.write_text(
            toml_settings(f"root {fx.code}\nprofile team-a 2\nrepo projects/app team-a\n"), encoding="utf-8"
        )
        with mock.patch("fluffle.cli.user_state_dir", return_value=link):
            config = parse_config(conf)
            state = State(link.resolve())  # what _load opens at startup: A
            self.assertEqual(state.root, fx.state.root)
            os.unlink(link)
            os.symlink(state_b, link)  # the default is repointed to B before the handler is built
            server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
            port = server.server_address[1]
            token = "test-dashboard-token"
            server.RequestHandlerClass = dashboard.make_handler(config, state, UTC, port, dashboard_token=token)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def stop() -> None:
                server.shutdown()
                server.server_close()

            self.addCleanup(stop)
            # The guard compares the refreshed default (B) with the opened state (A), so the refresh is refused.
            req = urllib.request.Request(f"http://127.0.0.1:{port}/api/data", headers={"X-Fluffle-Token": token})
            with urllib.request.urlopen(req) as response:
                body = response.read().decode("utf-8")
        self.assertIn("state directory changed", body)
        self.assertEqual(state.root, fx.state.root)
        self.assertIn(fx.report_id, body)


class FirstRunSetupTests(unittest.TestCase):
    """Settings the CLI loaded stay required even if the file vanishes before the handler is built."""

    def serve_handler(self, **kwargs: object) -> str:
        fx = DashboardFixture(self)
        fx.conf.unlink()  # the file disappears after the CLI parsed it
        server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        port = server.server_address[1]
        token = "test-dashboard-token"
        server.RequestHandlerClass = dashboard.make_handler(
            fx.config, fx.state, UTC, port, dashboard_token=token, **kwargs
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop() -> None:
            server.shutdown()
            server.server_close()

        self.addCleanup(stop)
        self.token = token
        return f"http://127.0.0.1:{port}"

    def setup_root(self, base: str) -> tuple[int, str]:
        req = urllib.request.Request(
            base + "/api/setup/root", data=json.dumps({"root": "relative"}).encode(), method="POST"
        )
        req.add_header("Content-Type", "application/json")
        req.add_header("X-Fluffle", "1")
        req.add_header("X-Fluffle-Token", self.token)
        req.add_header("Origin", base)
        req.add_header("Sec-Fetch-Site", "same-origin")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.read().decode()

    def test_loaded_settings_that_vanish_keep_setup_closed(self) -> None:
        status, body = self.setup_root(self.serve_handler(settings_loaded=True))
        self.assertEqual(status, 400)
        self.assertIn("The settings file is missing", body)

    def test_without_loaded_settings_first_run_setup_is_offered(self) -> None:
        status, body = self.setup_root(self.serve_handler())
        self.assertEqual(status, 400)
        self.assertIn("Choose an existing folder", body)


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = DashboardFixture(self)

    def run_cli(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = main(["--config", str(self.fx.conf), *argv])
        return rc, out.getvalue()

    def test_check_config_lists_mappings(self) -> None:
        rc, text = self.run_cli("check-config")
        self.assertEqual(rc, 0)
        self.assertIn("profile team-a: 2/hour, 1 repo(s)", text)

    def test_missing_config_is_a_usage_error(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = main(["--config", str(self.fx.base / "nope.toml"), "check-config"])
        self.assertEqual(rc, 2)

    def test_history_json_and_last(self) -> None:
        state_dir = self.fx.conf.parent / ".fluffle"
        rc, text = self.run_cli("--state-dir", str(state_dir), "history", "--json", "-n", "1")
        self.assertEqual(rc, 0)
        rows = json.loads(text)
        self.assertEqual([r["request_id"] for r in rows], ["failed-run"])

    def test_dashboard_snapshot_is_written_to_state_dir(self) -> None:
        state_dir = self.fx.base / "state"
        rc, _ = self.run_cli("--state-dir", str(state_dir), "dashboard")
        self.assertEqual(rc, 0)
        self.assertTrue((state_dir / "dashboard.html").is_file())

    def test_live_dashboard_can_start_without_settings(self) -> None:
        self.fx.conf.unlink()
        with mock.patch.object(dashboard, "serve") as serve:
            rc, _ = self.run_cli("--state-dir", str(self.fx.state.root), "dashboard", "--serve")
        self.assertEqual(rc, 0)
        config, state, _, _ = serve.call_args.args
        self.assertFalse(config.profiles)
        self.assertEqual(state.root, self.fx.state.root.resolve())
        self.assertFalse(self.fx.conf.exists())
        self.assertIs(serve.call_args.kwargs["settings_loaded"], False)

    def test_review_options_follow_the_repository(self) -> None:
        args = build_parser().parse_args(["review", "--dry-run", "/some/repo", "--base", "main"])
        self.assertTrue(args.dry_run)
        self.assertEqual(args.repo, "/some/repo")
        self.assertEqual(args.review_args, ["--base", "main"])

    def test_unknown_time_zone_is_rejected(self) -> None:
        rc, _ = self.run_cli("dashboard", "--tz", "Not/AZone")
        self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()

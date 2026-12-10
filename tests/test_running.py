"""Live state: running reviews appear while they run, and entries from dead processes are dropped."""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fluffle import state
from fluffle.state import State, utc_iso


class RunningStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = State(Path(self._tmp.name) / "state")

    def test_running_review_is_listed_until_cleared(self) -> None:
        self.state.mark_running(
            "rid-1",
            {
                "profile": "team-a",
                "repository": "projects/x",
                "branch": "main",
                "started_at_utc": utc_iso(),
                "pid": os.getpid(),
            },
        )
        rows = self.state.list_running()
        self.assertEqual([r["request_id"] for r in rows], ["rid-1"])
        self.assertEqual(rows[0]["profile"], "team-a")
        self.state.clear_running("rid-1")
        self.assertEqual(self.state.list_running(), [])

    def test_entry_from_a_process_that_exited_is_dropped(self) -> None:
        self.state.mark_running(
            "ghost",
            {"profile": "team-a", "repository": "r", "branch": "b", "started_at_utc": utc_iso(), "pid": 123},
        )
        with mock.patch.object(state, "pid_alive", return_value=False):
            self.assertEqual(self.state.list_running(), [])
        self.assertFalse((self.state.running_dir() / "ghost.json").exists())

    def test_very_old_entries_are_ignored(self) -> None:
        self.state.mark_running(
            "old",
            {
                "profile": "team-a",
                "repository": "r",
                "branch": "b",
                "started_at_utc": utc_iso(time.time() - 7 * 3600),
                "pid": os.getpid(),
            },
        )
        self.assertEqual(self.state.list_running(), [])

    def test_heartbeat_does_not_make_an_invalid_start_time_usable(self) -> None:
        self.state.mark_running(
            "invalid-start",
            {"started_at_utc": "invalid", "heartbeat_at_utc": utc_iso()},
        )
        self.assertEqual(self.state.list_running(), [])

    def test_unreadable_entry_is_skipped(self) -> None:
        self.state.running_dir().mkdir(parents=True)
        (self.state.running_dir() / "bad.json").write_text("{not json", encoding="utf-8")
        self.assertEqual(self.state.list_running(), [])

    def test_clear_keeps_the_finished_log_under_logs(self) -> None:
        self.state.mark_running(
            "rid-2",
            {"profile": "team-a", "repository": "r", "branch": "b", "started_at_utc": utc_iso(), "pid": os.getpid()},
        )
        self.state.running_log("rid-2").write_text("final error\n", encoding="utf-8")
        self.state.clear_running("rid-2")
        self.assertFalse(self.state.running_log("rid-2").exists())
        self.assertFalse((self.state.running_dir() / "rid-2.json").exists())
        self.assertEqual(self.state.retained_log("rid-2").read_text(encoding="utf-8"), "final error\n")

    def test_clear_prunes_retained_logs_older_than_the_limit(self) -> None:
        self.state.logs_dir().mkdir(parents=True)
        old = self.state.retained_log("old")
        old.write_text("old\n", encoding="utf-8")
        ancient = time.time() - state.RETAINED_LOG_SECONDS - 60
        os.utime(old, (ancient, ancient))
        self.state.running_dir().mkdir(parents=True, exist_ok=True)
        self.state.running_log("new").write_text("new\n", encoding="utf-8")
        self.state.clear_running("new")
        self.assertFalse(old.exists())
        self.assertTrue(self.state.retained_log("new").exists())

    def test_clear_with_no_live_log_keeps_nothing(self) -> None:
        self.state.clear_running("no-log")
        self.assertFalse(self.state.logs_dir().exists())

    def test_a_failed_log_move_is_reported_and_does_not_raise(self) -> None:
        self.state.running_dir().mkdir(parents=True, exist_ok=True)
        self.state.running_log("rid-move").write_text("x\n", encoding="utf-8")
        with mock.patch.object(Path, "replace", side_effect=OSError("disk full")), mock.patch("sys.stderr") as err:
            self.state.clear_running("rid-move")
        self.assertFalse((self.state.running_dir() / "rid-move.json").exists())
        text = "".join(str(c.args[0]) for c in err.write.call_args_list if c.args)
        self.assertIn("could not keep the output of rid-move", text)

    def test_a_log_pruned_by_another_finisher_is_skipped(self) -> None:
        self.state.running_dir().mkdir(parents=True, exist_ok=True)
        self.state.running_log("rid-race").write_text("x\n", encoding="utf-8")
        ghost = self.state.logs_dir() / "ghost.log"  # listed, then removed by another finisher
        with mock.patch.object(Path, "glob", return_value=iter([ghost])):
            self.state.clear_running("rid-race")
        self.assertTrue(self.state.retained_log("rid-race").exists())

    def test_a_marker_that_cannot_be_removed_is_reported_and_the_entry_is_still_cleared(self) -> None:
        self.state.running_dir().mkdir(parents=True, exist_ok=True)
        self.state.mark_running("rid-m", {"profile": "team-a", "status": "running", "pid": os.getpid()})
        self.state.request_cancel("rid-m")
        real_unlink = Path.unlink

        def locked_marker(path, *args, **kwargs):
            if path.name.endswith(".cancel"):
                raise PermissionError("locked")
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", locked_marker), mock.patch("sys.stderr") as err:
            self.state.clear_running("rid-m")
        self.assertFalse((self.state.running_dir() / "rid-m.json").exists())
        text = "".join(str(c.args[0]) for c in err.write.call_args_list if c.args)
        self.assertIn("could not remove rid-m.cancel", text)

    def test_a_log_whose_presence_cannot_be_checked_does_not_stop_clear_running(self) -> None:
        self.state.running_dir().mkdir(parents=True, exist_ok=True)
        self.state.running_log("rid-x").write_text("x", encoding="utf-8")
        with mock.patch.object(Path, "is_file", side_effect=OSError("denied")), mock.patch("sys.stderr") as err:
            self.state.clear_running("rid-x")
        text = "".join(str(c.args[0]) for c in err.write.call_args_list if c.args)
        self.assertIn("could not keep the output of rid-x", text)

    def test_stop_queued_cancels_only_a_review_that_is_still_waiting(self) -> None:
        self.state.mark_running("rid-q", {"status": "waiting", "pid": os.getpid()})
        self.assertTrue(self.state.stop_queued("rid-q"))
        self.assertTrue(self.state.cancel_requested("rid-q"))
        self.state.mark_running("rid-r", {"status": "running", "pid": os.getpid()})
        self.assertFalse(self.state.stop_queued("rid-r"))
        self.assertFalse(self.state.cancel_requested("rid-r"))
        self.assertFalse(self.state.stop_queued("rid-missing"))

    def test_a_cancel_request_is_removed_with_the_entry(self) -> None:
        self.state.request_cancel("rid-c")
        self.assertTrue(self.state.cancel_requested("rid-c"))
        self.state.clear_running("rid-c")
        self.assertFalse(self.state.cancel_requested("rid-c"))


class WaitForSlotTests(unittest.TestCase):
    def test_waiting_review_is_marked_then_launches_when_a_slot_frees(self) -> None:
        from unittest import mock

        from fluffle import review

        with tempfile.TemporaryDirectory() as tmp:
            state = State(Path(tmp) / "state")
            ledger = state.review_dir("team-a") / ".ledger"
            ledger.parent.mkdir(parents=True, exist_ok=True)
            ledger.write_text(f"{int(time.time())}\n", encoding="utf-8")
            seen: list[str] = []

            def fake_sleep(_seconds: float) -> None:
                info = state.running_info("rid-w")
                seen.append(info["status"] if info else "none")
                ledger.unlink()  # the slot frees up

            with mock.patch.object(review.time, "sleep", side_effect=fake_sleep):
                review._wait_for_slot(state, "team-a", 1, "rid-w", "projects/x", "main")
            self.assertEqual(seen, ["waiting"])
            # On success the helper returns; the caller replaces the waiting entry with a running one.
            self.assertEqual(state.running_info("rid-w")["status"], "waiting")


class RunContainerLogTests(unittest.TestCase):
    def test_output_is_written_to_the_log_and_returned_exit_code(self) -> None:
        from fluffle import docker

        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "live" / "rid.log"
            code = "import sys; print('hello from review'); print('second'); sys.exit(3)"
            rc = docker.run_container([sys.executable, "-c", code], log_path=log)
            self.assertEqual(rc, 3)
            self.assertEqual(log.read_text(encoding="utf-8"), "hello from review\nsecond\n")


if __name__ == "__main__":
    unittest.main()

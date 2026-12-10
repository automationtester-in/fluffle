"""Shared fixtures for the tests: a settings file, a root folder with git repositories, and a state folder.

Nothing here talks to Docker, GitHub or the network. Tests that need those patch them explicitly.
"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from fluffle.state import State


class Workspace:
    """A temporary root folder, a profiles.conf that maps repositories, and a state folder."""

    def __init__(self, test: unittest.TestCase, *, limit: int = 2) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.root = self.base / "code"
        self.root.mkdir()
        self.conf = self.base / "profiles.conf"
        self.state_dir = self.base / "state"
        self.conf.write_text(
            f"root {self.root}\nstate {self.state_dir}\nprofile team-a {limit}\nprofile team-b {limit}\n"
            "repo projects/app team-a\n",
            encoding="utf-8",
        )
        self.add_repo("projects/app")
        self.state = State(self.state_dir)
        self.state.ensure_profile("team-a")

    def add_repo(self, rel: str) -> Path:
        """Create a folder with the structure of a Git directory (HEAD, objects, refs). No commit is made."""
        path = self.root / rel
        git = path / ".git"
        (git / "objects").mkdir(parents=True, exist_ok=True)
        (git / "refs").mkdir(exist_ok=True)
        (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8", newline="\n")
        return path

    def config(self):
        from fluffle.config import parse_config

        return parse_config(self.conf)

    def argv(self, *args: str) -> list[str]:
        return ["--config", str(self.conf), "--state-dir", str(self.state_dir), *args]

    def stamp(self, profile: str, count: int) -> None:
        """Record count reviews started just now, so the hourly window is full."""
        now = int(time.time())
        ledger = self.state.review_dir(profile) / ".ledger"
        ledger.write_text("".join(f"{now}\n" for _ in range(count)), encoding="utf-8")

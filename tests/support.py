"""Shared fixtures for the tests: a settings file, a root folder with git repositories, and a state folder.

Nothing here talks to Docker, GitHub or the network. Tests that need those patch them explicitly.
"""

from __future__ import annotations

import json
import tempfile
import time
import tomllib
import unittest
from pathlib import Path

from fluffle.config import legacy_document, render_settings
from fluffle.state import State


def toml_settings(text: str) -> str:
    """Tests describe settings in the compact one-record-per-line form; this renders them as config.toml.

    It uses the same converter as 'fluffle setup', so a test reads exactly what a converted file holds.
    """
    return render_settings(legacy_document(text))


def toml_path(path: Path) -> str:
    """A path as a TOML string. ASCII-only JSON would write an emoji as two escapes that TOML refuses."""
    return json.dumps(str(path), ensure_ascii=False)


class Workspace:
    """A temporary root folder, a config.toml that maps repositories, and a state folder."""

    def __init__(self, test: unittest.TestCase, *, limit: int = 2) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.root = self.base / "code"
        self.root.mkdir()
        self.conf = self.base / "config.toml"
        self.state_dir = self.base / "state"
        self.lines = (
            f"root {self.root}\nstate {self.state_dir}\nprofile team-a {limit}\nprofile team-b {limit}\n"
            "repo projects/app team-a\n"
        )
        self.write_settings(self.lines)
        self.add_repo("projects/app")
        self.state = State(self.state_dir)
        self.state.ensure_profile("team-a")

    def write_settings(self, lines: str) -> None:
        """Replace the settings with these compact records, written as TOML."""
        self.lines = lines
        self.conf.write_text(toml_settings(lines), encoding="utf-8")

    def append_settings(self, lines: str) -> None:
        """Add compact records to the settings, written as TOML."""
        self.write_settings(self.lines + lines)

    def change_settings(self, **values: str) -> str:
        """Change top-level settings in the saved file and return its new text. Safe for Windows paths."""
        doc = tomllib.loads(self.conf.read_text(encoding="utf-8"))
        text = render_settings({**doc, **values})
        self.conf.write_text(text, encoding="utf-8")
        return text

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

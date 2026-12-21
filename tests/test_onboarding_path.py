"""One onboarding path: README, `fluffle setup`, the home screen and the dashboard name the same next step.

The commands live in fluffle.setup. These tests fail when any surface drifts from them.
"""

from __future__ import annotations

import io
import re
import unittest
from html import escape
from pathlib import Path
from unittest import mock

from fluffle import cli, dashboard, setup

README = Path(__file__).resolve().parents[1] / "README.md"
README_REPO = "~/code/projects/service-one"


def readme_quick_start() -> list[str]:
    """The commands in the README quick-start code block, without trailing comments."""
    text = README.read_text(encoding="utf-8")
    section = text.split("## Quick start\n", 1)[1].split("\n## ", 1)[0]
    block = re.search(r"```bash\n(.*?)```", section, re.S)
    assert block is not None, "README quick start has no bash block"
    return [line.split("#", 1)[0].strip() for line in block.group(1).splitlines() if line.strip()]


class OnboardingPathTests(unittest.TestCase):
    def test_readme_quick_start_is_the_onboarding_steps_in_order(self) -> None:
        expected = [step.replace("<repo>", README_REPO) for step in setup.ONBOARDING_STEPS]
        self.assertEqual(readme_quick_start(), expected)

    def test_readme_quick_start_offers_pipx_and_names_the_next_step(self) -> None:
        section = README.read_text(encoding="utf-8").split("## Quick start\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn("pipx install fluffle", section)
        self.assertIn(f"`{setup.NEXT_STEP_COMMAND}`", section)
        self.assertIn(setup.DASHBOARD_COMMAND, section)

    def test_dashboard_first_run_screen_names_setup_and_the_next_step(self) -> None:
        page = dashboard.render_html({}, served=True)
        hint = page.split('id="setup-first-run"', 1)[1].split("</p>", 1)[0]
        self.assertIn(f"<code>{escape(setup.SETUP_COMMAND)}</code>", hint)
        self.assertIn(f"<code>{escape(setup.NEXT_STEP_COMMAND)}</code>", hint)
        self.assertNotIn("__NEXT_STEP__", page)
        self.assertNotIn("__SETUP_COMMAND__", page)

    def test_home_screen_get_started_follows_the_onboarding_order(self) -> None:
        output = io.StringIO()
        with mock.patch.object(cli, "console", cli.Console(file=output, width=100, color_system=None)):
            self.assertEqual(cli.main([]), 0)
        page = output.getvalue()
        started = page.split("Get started", 1)[1].split("Profiles and usage", 1)[0]
        positions = [started.index(step) for step in setup.ONBOARDING_STEPS[1:]]
        self.assertEqual(positions, sorted(positions))
        self.assertIn(setup.DASHBOARD_COMMAND, started)


if __name__ == "__main__":
    unittest.main()

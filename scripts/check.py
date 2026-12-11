#!/usr/bin/env python3
"""Run every local quality and security gate. The git hooks and CI both call this script.

Modes:
  --mode staged   pre-commit: lint and scan what is staged (fast)
  --mode full     pre-push and CI: unit tests, lint, every scanner, full-history secret scan

Missing tools fail the run by default, so a gate cannot pass silently. Pass --skip-missing to
skip them on a laptop that lacks an optional tool; CI never uses that flag.

Works on macOS, Windows, and Linux. Markdown link parsing uses markdown-it-py from the dev group.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable or "python3"


@dataclass(frozen=True)
class Step:
    name: str
    cmd: list[str]
    tool: str | None  # executable that must exist on PATH, or None for python-only steps
    modes: tuple[str, ...]


def steps(mode: str) -> list[Step]:
    all_steps = [
        Step(
            "unit tests",
            [PY, "-W", "error::ResourceWarning", "-m", "unittest", "discover", "-s", "tests", "-t", "."],
            None,
            ("staged",),
        ),
        # The full gate runs the same tests under coverage, and fails below 100% branch coverage.
        Step(
            "unit tests with branch coverage",
            [
                PY,
                "-W",
                "error::ResourceWarning",
                "-m",
                "coverage",
                "run",
                "-m",
                "unittest",
                "discover",
                "-s",
                "tests",
                "-t",
                ".",
            ],
            "coverage",
            ("full",),
        ),
        Step("Markdown links and heading anchors", [PY, "scripts/check_links.py"], None, ("staged", "full")),
        Step("coverage must be 100%", [PY, "-m", "coverage", "report"], "coverage", ("full",)),
        Step("ruff lint", ["ruff", "check", "."], "ruff", ("staged", "full")),
        Step("ruff format (check only)", ["ruff", "format", "--check", "."], "ruff", ("staged", "full")),
        Step(
            "PII and forbidden-file scan (staged)" if mode == "staged" else "PII and forbidden-file scan",
            [PY, "scripts/check_pii.py", *(["--staged"] if mode == "staged" else [])],
            None,
            ("staged", "full"),
        ),
        Step(
            "gitleaks (staged changes)",
            ["gitleaks", "git", "--pre-commit", "--staged", "--redact", "--no-banner", "--config", ".gitleaks.toml"],
            "gitleaks",
            ("staged",),
        ),
        Step(
            "gitleaks (working tree)",
            ["gitleaks", "dir", ".", "--redact", "--no-banner", "--config", ".gitleaks.toml"],
            "gitleaks",
            ("full",),
        ),
        Step(
            "gitleaks (git history)",
            ["gitleaks", "git", ".", "--log-opts=--all", "--redact", "--no-banner", "--config", ".gitleaks.toml"],
            "gitleaks",
            ("full",),
        ),
        Step(
            "shellcheck (entrypoint)",
            ["shellcheck", "--severity=style", "src/fluffle/image/entrypoint.sh"],
            "shellcheck",
            ("staged", "full"),
        ),
        Step("bandit (medium and high)", [PY, "-m", "bandit", "-r", "src", "scripts", "-ll", "-q"], None, ("full",)),
    ]
    return [step for step in all_steps if mode in step.modes]


def run(step: Step, skip_missing: bool) -> str:
    if step.tool and shutil.which(step.tool) is None:
        if skip_missing:
            return "skipped (not installed)"
        print(f"FAIL  {step.name}: '{step.tool}' is not installed. Install it or pass --skip-missing locally.")
        return "missing"
    if step.cmd[:3] == [PY, "-m", "bandit"]:
        # bandit is optional locally; treat it like any other missing tool.
        probe = subprocess.run([PY, "-m", "bandit", "--version"], capture_output=True, check=False)
        if probe.returncode != 0:
            if skip_missing:
                return "skipped (not installed)"
            print(f"FAIL  {step.name}: bandit is not installed. Run: uv sync --locked")
            return "missing"
    print(f"\n==> {step.name}")
    # Git sets GIT_INDEX_FILE, GIT_DIR and friends for hooks. The unit tests run their own git
    # commands and must not inherit them, so they are removed for that step only. The staged
    # scanners need GIT_INDEX_FILE: during 'git commit -a' or 'git commit <path>' it points at the
    # index that holds what is about to be committed.
    if "unittest" in step.cmd:
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    else:
        env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ROOT / "src"), env.get("PYTHONPATH", "")]))
    proc = subprocess.run(step.cmd, cwd=ROOT, env=env, check=False)
    return "pass" if proc.returncode == 0 else "fail"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=("staged", "full"), default="full")
    parser.add_argument("--skip-missing", action="store_true", help="skip optional tools that are not installed")
    args = parser.parse_args(argv)

    results: list[tuple[str, str]] = []
    for step in steps(args.mode):
        results.append((step.name, run(step, args.skip_missing)))

    print("\nSummary:")
    failed = False
    for name, status in results:
        print(f"  {status:<24} {name}")
        if status in ("fail", "missing"):
            failed = True
    if failed:
        print("\nChecks failed. Fix the findings above before committing or pushing.")
        return 1
    print("\nAll checks passed.")
    return 0


if __name__ == "__main__":
    os.chdir(ROOT)
    sys.exit(main())

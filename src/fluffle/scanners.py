"""Offline, snapshot-oriented adapters for optional static analysis tools."""

from __future__ import annotations

import json
import re
from pathlib import PurePosixPath
from typing import Any

NAMES = (
    "opengrep",
    "semgrep",
    "trivy",
    "osv-scanner",
    "zizmor",
    "gitleaks",
    "bandit",
    "ruff",
    "shellcheck",
)
_MAX_FINDINGS = 100
_MAX_TEXT = 1_048_576


def _safe_path(value: Any) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 4096:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in value) or "\\" in value:
        return None
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in value.split("/")):
        return None
    return str(path)


def _line(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and 1 <= value <= 2**31 - 1:
        return value
    return None


def finding(path: Any, line: Any, rule: Any) -> dict[str, Any] | None:
    if isinstance(path, str):
        path = path.removeprefix("/scan/").removeprefix("./")
    safe_path = _safe_path(path)
    safe_line = _line(line)
    if not safe_path or safe_line is None:
        return None
    if isinstance(rule, int) and not isinstance(rule, bool):
        rule = str(rule)
    if not isinstance(rule, str) or not rule or len(rule) > 200 or not re.fullmatch(r"[A-Za-z0-9_.:/-]+", rule):
        return None
    return {"path": safe_path, "line": safe_line, "rule": rule}


def _rows(name: str, data):
    """Yield metadata only. Treat unsupported schemas as failures, even on exit zero."""
    if name in {"opengrep", "semgrep", "bandit", "osv-scanner"}:
        rows = data["results"]
    elif name == "trivy":
        # Trivy omits Results for a valid filesystem report without targets.
        if (
            "Results" not in data
            and data["SchemaVersion"] == 2
            and data["ArtifactType"] == "filesystem"
            and data["ReportID"]
        ):
            return
        rows = data["Results"]
    elif name == "zizmor":
        runs = data["runs"]
        if not isinstance(runs, list) or not runs:
            raise ValueError
        for run in runs:
            rows = run["results"]
            if not isinstance(rows, list):
                raise ValueError
            for row in rows:
                loc = row["locations"][0]["physicalLocation"]
                yield loc["artifactLocation"]["uri"], loc["region"]["startLine"], row["ruleId"]
        return
    else:
        rows = data
    if not isinstance(rows, list):
        raise ValueError
    for row in rows:
        if name in {"opengrep", "semgrep"}:
            yield row["path"], row["start"]["line"], row["check_id"]
        elif name == "trivy":
            for group, key in (
                ("Vulnerabilities", "VulnerabilityID"),
                ("Misconfigurations", "ID"),
                ("Secrets", "RuleID"),
            ):
                for value in row.get(group, []):
                    yield row["Target"], value.get("StartLine", 1), value[key]
        elif name == "osv-scanner":
            for package in row["packages"]:
                for vuln in package["vulnerabilities"]:
                    yield row["source"]["path"], 1, vuln["id"]
        elif name == "gitleaks":
            yield row["File"], row["StartLine"], row["RuleID"]
        elif name == "bandit":
            yield row["filename"], row["line_number"], row["test_id"]
        elif name == "ruff":
            yield row["filename"], row["location"]["row"], row["code"]
        else:
            yield row["file"], row["line"], row["code"]


def arguments(name: str, files: list[str]) -> list[str] | None:
    """Run image-owned rules. No shell, repository-supplied options or automatic updates."""
    paths = [p for p in files if _safe_path(p)]
    if not paths or name not in NAMES:
        return None
    if name == "osv-scanner":
        paths = [
            p for p in paths if PurePosixPath(p).name in {"requirements.txt", "uv.lock", "poetry.lock", "Pipfile.lock"}
        ]
    elif name in {"ruff", "bandit", "opengrep", "semgrep"}:
        paths = [p for p in paths if p.endswith((".py", ".pyi"))]
    elif name == "shellcheck":
        paths = [p for p in paths if p.endswith((".sh", ".bash", ".ksh", ".dash"))]
    elif name == "zizmor":
        paths = [p for p in paths if p.startswith(".github/workflows/") and p.endswith((".yml", ".yaml"))]
    if not paths:
        return None
    commands = {
        "ruff": ["check", "--isolated", "--no-cache", "--output-format", "json"],
        "bandit": ["-f", "json", "-q", "--ignore-nosec"],
        "shellcheck": ["--norc", "--format=json"],
        "zizmor": ["--offline", "--no-config", "--format", "sarif"],
    }
    if name in commands:
        return [name, *commands[name], "--", *paths]
    if name in {"opengrep", "semgrep"}:
        return [
            name,
            "scan",
            "--config",
            f"/opt/fluffle/rules/{name}",
            "--json",
            *(["--metrics=off", "--disable-version-check"] if name == "semgrep" else []),
            "--no-git-ignore",
            ".",
        ]
    if name == "trivy":
        return [
            name,
            "fs",
            "--offline-scan",
            "--disable-telemetry",
            "--skip-version-check",
            "--ignorefile",
            "/dev/null",
            "--skip-db-update",
            "--skip-java-db-update",
            "--skip-check-update",
            "--scanners",
            "vuln,misconfig,secret",
            "--format",
            "json",
            ".",
        ]
    if name == "osv-scanner":
        return [name, "scan", "source", "--offline", "--offline-vulnerabilities", "--format", "json", "-r", "."]
    return [
        name,
        "dir",
        "--no-banner",
        "--redact",
        "--ignore-gitleaks-allow",
        "--report-format",
        "json",
        "--report-path",
        "-",
        ".",
    ]


def parse(name: str, rc: int, output: str) -> dict[str, Any]:
    findings = []
    try:
        if name not in NAMES or len(output) > _MAX_TEXT:
            raise ValueError
        data = json.loads(output)
        partial = isinstance(data, dict) and bool(data.get("errors"))
        count = 0
        for fields in _rows(name, data):
            item = finding(*fields)
            if not item:
                raise ValueError
            count += 1
            if count <= _MAX_FINDINGS:
                findings.append(item)
        if partial or rc not in (0, 1) or (rc == 1 and not findings):
            raise ValueError
        status = "findings" if findings else "clean"
    except (KeyError, AttributeError, IndexError, TypeError, ValueError, RecursionError):
        status = "partial" if findings else "failed"
        count = len(findings)
    return {"status": status, "count": count, "findings": findings}

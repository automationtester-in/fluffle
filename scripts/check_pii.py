#!/usr/bin/env python3
"""Scan tracked (or staged) files for personal data and for files that must never be committed.

Built-in checks (generic, safe to publish):
  * email addresses (placeholder domains such as example.com are allowed)
  * absolute home-directory paths that name a real user (/Users/<name>, /home/<name>, C:\\Users\\<name>)
  * private and public-looking IPv4 addresses (documentation ranges are allowed)
  * state, credential, and report files that must stay local

Personal terms that must never appear in the repository (your name, handle, employer, real
repository names) belong in a local denylist that is NOT committed. Point to it with
FLUFFLE_PII_DENYLIST, or create .pii-denylist in the repository root (it is git-ignored):

    one term per line, case-insensitive, '#' comments allowed

Matches are reported with the file, line, and check name only. The matched text is redacted,
so running this in CI or pre-commit logs does not repeat the data it found.

Exit status: 0 clean, 1 findings, 2 usage or environment error.
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

PLACEHOLDER_DOMAINS = {
    "example.com",
    "example.org",
    "example.net",
    "localhost",
    "invalid",
    "users.noreply.github.com",
}
# Service addresses that publish no person's address: GitHub's web-UI and squash committer, Dependabot's
# sign-off, and the no-reply trailer that Claude Code writes on commits it helps create.
SERVICE_EMAILS = {"noreply@github.com", "support@github.com", "noreply@anthropic.com"}
PLACEHOLDER_USERS = {
    "you",
    "user",
    "username",
    "name",
    "example",
    "your-name",
    "coderabbit",  # the container's own unprivileged account
    "runner",  # GitHub Actions runner paths
    "vsts",
    "public",
    "shared",
    "default",
}
EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
HOME_PATH_RE = re.compile(r"(?<![\w.])(?:/Users/|/home/|[A-Za-z]:\\\\?Users\\\\?)([^/\\\s'\"`:]+)")
IPV4_RE = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d{1,3}){3})(?![\d.])")

FORBIDDEN_PATH_PARTS = (".secrets/", ".data/", ".fluffle/", "secrets/", "data/")
FORBIDDEN_NAMES = {
    "config.toml",
    "config.toml.lock",
    "profiles.conf",
    "profiles.conf.lock",
    ".pii-denylist",
    ".runs.lock",
    ".ledger",
}
# Timestamped copies that Fluffle keeps of its settings, such as config.20261222T093015Z.toml. They keep
# the suffix of the settings file, which --config lets a person choose or leave out.
SETTINGS_BACKUP_RE = re.compile(r".+\.\d{8}T\d{6}Z(?:-\d+)?(?:\.[^.]+)?")
FORBIDDEN_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx", ".csv")
# Files that are allowed to contain the forbidden-looking words above.
SCANNER_EXEMPT = {"scripts/check_pii.py", "tests/test_pii_scanner.py"}


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    check: str
    detail: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.check}: {self.detail}"


def redact(text: str) -> str:
    if len(text) <= 4:
        return "***"
    return text[:2] + "***" + text[-1:]


def load_denylist(path: Path, *, optional: bool = False) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if optional:
            return []
        raise
    terms = []
    for raw in text.splitlines():
        term = raw.strip()
        if term and not term.startswith("#"):
            terms.append(term.lower())
    return terms


def _ip_is_allowed(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if ip.is_loopback or ip.is_unspecified or ip.is_multicast:
        return True
    documentation = (
        ipaddress.ip_network("192.0.2.0/24"),
        ipaddress.ip_network("198.51.100.0/24"),
        ipaddress.ip_network("203.0.113.0/24"),
    )
    return any(ip in net for net in documentation)


# An action reference is owner/action@version. The slash before the @ is required, so an email
# value after uses: (user@example.invalid) is not exempt.
ACTION_REF_RE = re.compile(r"^\s*(?:-\s*)?uses:\s*[^\s@/]+/[^\s@]+@\S+")


def _blank_action_ref(line: str) -> str:
    """The line with only a leading 'uses: owner/action@v1' reference blanked out.

    The rest of the line is kept, so an address in a trailing comment is still scanned.
    """
    match = ACTION_REF_RE.match(line)
    if match is None:
        return line
    return " " * match.end() + line[match.end() :]


def allowed_emails_from(value: str) -> frozenset[str]:
    """Parse a comma-separated list of addresses the owner has approved for the published history."""
    return frozenset(part.strip().lower() for part in value.split(",") if part.strip())


def scan_text(
    path: str, text: str, denylist: list[str], *, allowed_emails: frozenset[str] = frozenset()
) -> list[Finding]:
    findings: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        # 'uses: owner/action@v1' pins an action version; the '@' is not an email address.
        for match in EMAIL_RE.finditer(_blank_action_ref(line)):
            domain = match.group(1).lower()
            if domain in PLACEHOLDER_DOMAINS or domain.endswith((".example", ".invalid", ".test")):
                continue
            if match.group(0).lower() in SERVICE_EMAILS or match.group(0).lower() in allowed_emails:
                continue
            findings.append(Finding(path, lineno, "email-address", redact(match.group(0))))
        for match in HOME_PATH_RE.finditer(line):
            user = match.group(1).lower()
            if user in PLACEHOLDER_USERS or user.startswith("<") or "$" in user or "{" in user:
                continue
            findings.append(Finding(path, lineno, "home-path", "/Users|/home|C:\\Users with a real user name"))
        for match in IPV4_RE.finditer(line):
            try:
                if _ip_is_allowed(match.group(1)):
                    continue
            except ValueError:
                continue
            findings.append(Finding(path, lineno, "ip-address", redact(match.group(1))))
    findings.extend(_scan_denylist(path, text, denylist))
    return findings


def _scan_denylist(path: str, text: str, denylist: list[str]) -> list[Finding]:
    findings: list[Finding] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        lowered_line = line.lower()
        for term in denylist:
            if term in lowered_line:
                findings.append(Finding(path, lineno, "denylisted-term", redact(term)))
    return findings


def forbidden_path(path: str) -> Finding | None:
    normalized = path.replace("\\", "/")
    name = normalized.rsplit("/", 1)[-1]
    if normalized.startswith(FORBIDDEN_PATH_PARTS) or any(
        f"/{part}" in f"/{normalized}" for part in FORBIDDEN_PATH_PARTS
    ):
        return Finding(path, 0, "state-file", "local state must not be committed")
    # Coverage data names the machine and the folders it ran in.
    if name == ".coverage" or name.startswith(".coverage."):
        return Finding(path, 0, "forbidden-file", "coverage data")
    if name in FORBIDDEN_NAMES or name.endswith(FORBIDDEN_SUFFIXES) or SETTINGS_BACKUP_RE.fullmatch(name):
        return Finding(path, 0, "forbidden-file", "credential, config, or data file name")
    return None


def _git(args: list[str], root: Path) -> bytes:
    proc = subprocess.run(["git", *args], cwd=root, capture_output=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode(errors="replace").strip() or "git failed")
    return proc.stdout


def list_files(root: Path, staged: bool) -> list[str]:
    if staged:
        out = _git(["diff", "--cached", "--name-only", "-z", "--diff-filter=ACMR"], root)
    else:
        out = _git(["ls-files", "--cached", "--others", "--exclude-standard", "-z"], root)
    return [p for p in out.decode("utf-8", errors="replace").split("\0") if p]


def scan_history(
    root: Path, denylist: list[str], allowed_emails: frozenset[str] = frozenset()
) -> tuple[list[Finding], int]:
    """Scan every reachable commit's files and metadata for personal data."""
    commits = _git(["rev-list", "--all"], root).decode("ascii", errors="replace").splitlines()
    findings: list[Finding] = []
    # The same blob and path often appear across many commits. Retain findings, not file contents.
    checked: dict[tuple[str, bytes], list[Finding]] = {}
    for commit in commits:
        short = commit[:12]
        identity = _git(["show", "-s", "--format=%an%x09%ae%x09%cn%x09%ce", commit], root).decode(
            "utf-8", errors="replace"
        )
        message = _git(["show", "-s", "--format=%B", commit], root).decode("utf-8", errors="replace")
        # Identities get every rule, so a private address, home path or IP in an author or committer field
        # is reported. The owner's approved addresses (FLUFFLE_PII_ALLOWED_EMAILS) and GitHub's service
        # addresses are the only exceptions.
        findings.extend(
            scan_text(f"history/{short}/commit-identity", identity, denylist, allowed_emails=allowed_emails)
        )
        findings.extend(scan_text(f"history/{short}/commit-message", message, denylist, allowed_emails=allowed_emails))
        tree = _git(["ls-tree", "-r", "-z", commit], root)
        for entry in tree.split(b"\0")[:-1]:
            attributes, name = entry.split(b"\t", 1)
            _, object_type, object_id = attributes.split()
            rel = name.decode("utf-8", errors="replace")
            path = f"history/{short}/{rel}"
            forbidden = forbidden_path(rel)
            if forbidden:
                findings.append(Finding(path, 0, forbidden.check, forbidden.detail))
            if rel in SCANNER_EXEMPT or object_type != b"blob":
                continue
            key = (rel, object_id)
            if key not in checked:
                data = _git(["cat-file", "blob", object_id.decode("ascii")], root)
                checked[key] = (
                    [] if b"\0" in data[:8000] else scan_text(path, data.decode("utf-8", errors="replace"), denylist)
                )
            findings.extend(Finding(path, item.line, item.check, item.detail) for item in checked[key])
    return findings, len(commits)


def read_file(root: Path, rel: str, staged: bool) -> bytes | None:
    if staged:
        proc = subprocess.run(["git", "show", f":{rel}"], cwd=root, capture_output=True, check=False)
        return proc.stdout if proc.returncode == 0 else None
    full = root / rel
    try:
        return full.read_bytes()
    except OSError:
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--staged", action="store_true", help="scan the Git index instead of the working tree")
    parser.add_argument(
        "--history", action="store_true", help="scan files and commit metadata in every reachable commit"
    )
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="repository root (default: current directory)")
    parser.add_argument(
        "--denylist",
        type=Path,
        help="local denylist file (default: $FLUFFLE_PII_DENYLIST or .pii-denylist)",
    )
    args = parser.parse_args(argv)

    root = args.root.resolve()
    try:
        files = list_files(root, args.staged)
    except (RuntimeError, OSError) as exc:
        print(f"error: cannot list files with git: {exc}", file=sys.stderr)
        return 2

    env_denylist = os.environ.get("FLUFFLE_PII_DENYLIST")
    explicit_denylist = args.denylist or (Path(env_denylist) if env_denylist else None)
    try:
        denylist = load_denylist(explicit_denylist or root / ".pii-denylist", optional=explicit_denylist is None)
    except (OSError, UnicodeError):
        print("error: cannot read the PII denylist. Check that it exists and is readable UTF-8 text.", file=sys.stderr)
        return 2

    if args.history:
        try:
            allowed = allowed_emails_from(os.environ.get("FLUFFLE_PII_ALLOWED_EMAILS", ""))
            findings, commit_count = scan_history(root, denylist, allowed)
        except (RuntimeError, OSError) as exc:
            print(f"error: cannot scan Git history: {exc}", file=sys.stderr)
            return 2
        for finding in findings:
            print(finding)
        if denylist:
            print(f"(checked against {len(denylist)} local denylist term(s))", file=sys.stderr)
        if findings:
            print(f"PII scan: {len(findings)} historical finding(s) across {commit_count} commit(s).", file=sys.stderr)
            return 1
        print(f"PII history scan: clean ({commit_count} commit(s) checked)")
        return 0

    findings: list[Finding] = []
    for rel in files:
        forbidden = forbidden_path(rel)
        if forbidden:
            findings.append(forbidden)
        if rel in SCANNER_EXEMPT:
            continue
        data = read_file(root, rel, args.staged)
        if data is None or b"\0" in data[:8000]:
            continue  # missing or binary
        text = data.decode("utf-8", errors="replace")
        findings.extend(scan_text(rel, text, denylist))

    for finding in findings:
        print(finding)
    if denylist:
        print(f"(checked against {len(denylist)} local denylist term(s))", file=sys.stderr)
    if findings:
        print(f"PII scan: {len(findings)} finding(s). Fix or remove them before committing.", file=sys.stderr)
        return 1
    print(f"PII scan: clean ({len(files)} file(s) checked)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

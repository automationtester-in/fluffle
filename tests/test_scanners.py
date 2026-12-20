"""Tests for the offline scanner command and output boundary."""

from __future__ import annotations

import json
import unittest

from fluffle import scanners


class ScannerTests(unittest.TestCase):
    def test_trivy_empty_filesystem_report(self):
        report = {"SchemaVersion": 2, "ArtifactType": "filesystem", "ReportID": "fixture"}
        self.assertEqual(scanners.parse("trivy", 0, json.dumps(report))["status"], "clean")
        self.assertEqual(scanners.parse("trivy", 1, json.dumps(report))["status"], "failed")
        self.assertEqual(scanners.parse("trivy", 0, "{}")["status"], "failed")
        for key, value in (("ArtifactType", "image"), ("SchemaVersion", 1), ("ReportID", ""), ("Results", None)):
            self.assertEqual(scanners.parse("trivy", 0, json.dumps({**report, key: value}))["status"], "failed")

    def test_names_and_command_contracts(self) -> None:
        for name in scanners.NAMES:
            command = scanners.arguments(
                name, ["requirements.txt", "src/a.py", "a.sh", ".github/workflows/ci.yml", "../escape", "/etc/passwd"]
            )
            self.assertEqual(command[0], name)
            self.assertNotIn("../escape", command)
            self.assertNotIn("/etc/passwd", command)
        self.assertIsNone(scanners.arguments("unknown", ["file.py"]))
        self.assertIsNone(scanners.arguments("ruff", ["../bad", "/absolute"]))
        self.assertIsNone(scanners.arguments("shellcheck", ["readme.md"]))

    def test_json_tool_formats_return_safe_fields(self) -> None:
        cases = {
            "opengrep": {
                "results": [
                    {
                        "path": "src/a.py",
                        "start": {"line": 2},
                        "check_id": "rule.x",
                        "extra": {"message": "private snippet"},
                    }
                ]
            },
            "semgrep": {"results": [{"path": "src/a.py", "start": {"line": 2}, "check_id": "rule.x"}]},
            "trivy": {
                "Results": [
                    {"Target": "requirements.txt", "Vulnerabilities": [{"VulnerabilityID": "CVE-1", "StartLine": 3}]}
                ]
            },
            "osv-scanner": {
                "results": [
                    {"source": {"path": "requirements.txt"}, "packages": [{"vulnerabilities": [{"id": "OSV-1"}]}]}
                ]
            },
            "zizmor": {
                "runs": [
                    {
                        "results": [
                            {
                                "ruleId": "untrusted-checkout",
                                "locations": [
                                    {
                                        "physicalLocation": {
                                            "artifactLocation": {"uri": ".github/workflows/ci.yml"},
                                            "region": {"startLine": 4},
                                        }
                                    }
                                ],
                            }
                        ]
                    }
                ]
            },
            "gitleaks": [
                {"File": "src/config.py", "StartLine": 5, "RuleID": "generic-secret", "Secret": "never-return"}
            ],
            "bandit": {
                "results": [{"filename": "src/a.py", "line_number": 6, "test_id": "B602", "issue_text": "private"}]
            },
            "ruff": [{"filename": "src/a.py", "location": {"row": 7}, "code": "E501", "message": "private"}],
            "shellcheck": [{"file": "scripts/a.sh", "line": 8, "code": 2001, "message": "private"}],
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                result = scanners.parse(name, 1, json.dumps(data))
                self.assertEqual(result["status"], "findings")
                self.assertEqual(result["count"], 1)
                self.assertEqual(set(result["findings"][0]), {"path", "line", "rule"})
                self.assertNotIn("private", json.dumps(result))
                self.assertNotIn("never-return", json.dumps(result))

    def test_zizmor_reads_all_sarif_runs(self):
        def parse(runs):
            return scanners.parse("zizmor", 0, json.dumps({"runs": runs}))

        location = {"artifactLocation": {"uri": "ci.yml"}, "region": {"startLine": 4}}
        result = {"ruleId": "untrusted-checkout", "locations": [{"physicalLocation": location}]}
        found = {"results": [result]}
        empty = {"results": []}
        self.assertEqual(parse([empty, empty])["status"], "clean")
        later = parse([empty, found, found])
        self.assertEqual(later["status"], "findings")
        self.assertEqual(later["count"], 2)
        self.assertEqual(parse([found, {}])["status"], "partial")
        for invalid in ([], {}, [empty, {"results": {}}]):
            self.assertEqual(parse(invalid)["status"], "failed")

    def test_results_must_be_valid(self):
        for output in ("", "broken", "null", "{}", "[{}]"):
            self.assertEqual(scanners.parse("ruff", 0, output)["status"], "failed")
        self.assertEqual(scanners.parse("unknown", 0, "[]")["status"], "failed")
        self.assertEqual(scanners.parse("ruff", 0, "[]")["status"], "clean")
        self.assertEqual(scanners.parse("ruff", 1, "[]")["status"], "failed")
        self.assertEqual(scanners.parse("bandit", 0, '{"results":false}')["status"], "failed")
        self.assertEqual(scanners.parse("bandit", 0, '{"results":[],"errors":["bad"]}')["status"], "failed")
        row = {"filename": "/scan/a.py", "location": {"row": 7}, "code": "F401"}
        self.assertEqual(scanners.parse("ruff", 0, json.dumps([row, {}]))["status"], "partial")
        result = scanners.parse("ruff", 1, json.dumps([row] * 105))
        self.assertEqual(result["count"], 105)
        self.assertEqual(len(result["findings"]), 100)
        self.assertEqual(result["findings"][0]["path"], "a.py")
        self.assertEqual(scanners.parse("ruff", 0, json.dumps([{**row, "filename": None}]))["status"], "failed")

    def test_rejects_unsafe_fields_and_skips_malformed_json_items(self) -> None:
        self.assertIsNone(scanners._safe_path("bad\\path"))
        self.assertIsNone(scanners._safe_path("bad\npath"))
        self.assertIsNone(scanners._safe_path("x" * 4097))
        self.assertIsNone(scanners._line(True))
        self.assertIsNone(scanners._line(0))
        self.assertIsNone(scanners.finding("x", 1, "bad secret"))
        self.assertIsNone(scanners.finding("x", 1, ""))
        self.assertIsNone(scanners.finding("x", 1, 10**300))

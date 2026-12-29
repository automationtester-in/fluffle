"""Reviews that apps posted on a GitHub pull request."""

from __future__ import annotations

import json
import subprocess
import unittest
from unittest import mock

from fluffle import onboard
from fluffle.cli import EXIT_OK, EXIT_USAGE
from fluffle.request_store import RequestStore
from tests.support import Workspace
from tests.test_cli_commands import run

HEAD, OLD = "a" * 40, "b" * 40
PULL = {"state": "open", "head": HEAD, "base": "c" * 40, "url": "https://github.com/alice-example/app/pull/7"}


def review(number: int, commit: str | None, **fields: object) -> dict:
    row = {"id": number, "reviewer": "reviewer-one[bot]", "state": "COMMENTED", "commit": commit, "text": True}
    row |= {"submitted_at": f"2026-12-{number:02}T00:00:00Z", "url": f"https://example.com/r{number}"}
    return row | fields


def comment(number: int, path: str = "src/a.py") -> dict:
    return {"review": number, "path": path, "url": "https://example.com/c"}


class HostedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace(self)
        origin = mock.patch.object(onboard, "origin_slug", return_value=("alice-example", "app"))
        self.origin = origin.start()
        self.addCleanup(origin.stop)

    def call(self, *args: str, reviews: tuple = (), comments: tuple = (), pull: dict = PULL):
        self.asked: list[list[str]] = []

        def gh(command: list[str], *, failed: str) -> str:
            self.asked.append(command)
            path = command[-3]
            rows = reviews if "/reviews" in path else comments if "/comments" in path else (pull,)
            return "".join(json.dumps(row) + "\n" for row in rows)

        with mock.patch.object(onboard, "_gh", side_effect=gh):
            return run(self.ws.argv("hosted", "projects/app", *(args or ("7",))))

    def found(self, **answers: object) -> dict:
        rc, output = self.call("7", "--json", **answers)
        self.assertEqual(rc, EXIT_OK)
        return json.loads(output.text)

    def test_each_review_is_tied_to_its_commit(self) -> None:
        for commit, scope, shown in (
            (HEAD, "current", "newest commit"),
            (OLD, "outdated", "OLDER COMMIT"),
            (None, "unknown", "UNKNOWN COMMIT"),
        ):
            with self.subTest(scope):
                row = self.found(reviews=(review(1, commit),))["reviews"][0]
                self.assertEqual((row["commit"], row["scope"]), (commit, scope))
                rc, output = self.call(reviews=(review(1, commit),))
                self.assertEqual(rc, EXIT_OK)
                self.assertIn(shown, " ".join(output.text.split()))

    def test_a_review_of_the_newest_commit_wins_over_a_later_one(self) -> None:
        rows = (review(1, OLD), review(2, HEAD), review(3, OLD), review(4, OLD, reviewer="another[bot]"))
        found = self.found(reviews=rows)["reviews"]
        self.assertEqual(
            [(row["reviewer"], row["url"][-2:]) for row in found], [("another[bot]", "r4"), ("reviewer-one[bot]", "r2")]
        )
        self.assertEqual(self.found(reviews=rows[:1] + rows[2:3])["reviews"][0]["url"][-2:], "r3")

    def test_a_reply_in_a_thread_is_not_a_review(self) -> None:
        reply = review(2, HEAD, text=False)
        self.assertEqual(self.found(reviews=(review(1, OLD), reply))["reviews"][0]["scope"], "outdated")
        self.assertEqual(self.found(reviews=(reply,))["reviews"], [])
        # Without a text, a verdict or a comment that starts a thread still makes it a review.
        self.assertEqual(len(self.found(reviews=({**reply, "state": "APPROVED"},))["reviews"]), 1)
        row = self.found(reviews=(reply,), comments=(comment(2), comment(9)))["reviews"][0]
        self.assertEqual(row["comments"], [{"path": "src/a.py", "url": "https://example.com/c"}])

    def test_only_reading_requests_for_every_page_are_sent(self) -> None:
        self.found()
        self.assertEqual(
            [command[-3] for command in self.asked],
            [
                f"repos/alice-example/app/pulls/7{part}"
                for part in ("/reviews?per_page=100", "/comments?per_page=100", "")
            ],
        )
        for command in self.asked:
            self.assertEqual("--paginate" in command, "?" in command[-3])
            self.assertFalse({"-X", "--method", "-f", "-F", "--field", "--input"} & set(command))

    def test_a_push_during_the_reads_leaves_no_earlier_review_as_the_newest(self) -> None:
        heads = [OLD]

        def gh(command: list[str], *, failed: str) -> str:
            path, now = command[-3], heads[-1]
            heads.append(HEAD)  # pushed after the first answer
            if "/comments" in path:
                return ""
            return json.dumps(review(1, OLD) if "/reviews" in path else {**PULL, "head": now}) + "\n"

        with mock.patch.object(onboard, "_gh", side_effect=gh):
            _, output = run(self.ws.argv("hosted", "projects/app", "7", "--json"))
        self.assertEqual(json.loads(output.text)["reviews"][0]["scope"], "outdated")

    def test_any_file_name_is_read(self) -> None:
        name = "src/caf\u00e9\u2028\u2029\x85.py"
        rows = {"/reviews": review(1, HEAD), "/comments": comment(1, name)}

        def gh(command: list[str], **options: object) -> subprocess.CompletedProcess:
            row = next((row for part, row in rows.items() if part in command[-3]), PULL)
            answer = json.dumps(row, ensure_ascii=False).encode() + b"\n"  # as gh writes it
            return subprocess.CompletedProcess(command, 0, answer.decode(str(options["encoding"])), "")

        with (
            mock.patch.object(onboard.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(onboard.subprocess, "run", side_effect=gh),
        ):
            _, output = run(self.ws.argv("hosted", "projects/app", "7", "--json"))
        self.assertEqual(json.loads(output.text)["reviews"][0]["comments"][0]["path"], name)

    def test_no_review_is_not_called_clean(self) -> None:
        rc, output = self.call()
        self.assertEqual(rc, EXIT_OK)
        self.assertIn("No app has posted a review", output.text)

    def test_text_from_github_cannot_drive_the_terminal(self) -> None:
        _, output = self.call(reviews=(review(1, HEAD, reviewer="x\x1b[2J[red]"),))
        self.assertNotIn("\x1b[2J", output.text)
        self.assertIn("[red]", "".join(output.text.split()))

    def test_a_pull_request_that_cannot_be_read_says_what_to_check(self) -> None:
        failed = subprocess.CompletedProcess([], 1, "", "HTTP 404")
        with (
            mock.patch.object(onboard.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(onboard.subprocess, "run", return_value=failed),
        ):
            rc, output = run(self.ws.argv("hosted", "projects/app", "7"))
        self.assertEqual(rc, EXIT_USAGE)
        self.assertIn("did not return pull request 7 of alice-example/app", " ".join(output.errtext.split()))
        # The pull request is read last, after a valid answer without reviews or comments.
        for answers in (
            ["<html>\n"],
            *(["", "", bad] for bad in ("<html>\n", "", "null\n", "{}\n", '{"head": null}\n')),
        ):
            with self.subTest(answers), mock.patch.object(onboard, "_gh", side_effect=answers) as gh:
                rc, output = run(self.ws.argv("hosted", "projects/app", "7"))
                self.assertEqual((rc, gh.call_count), (EXIT_USAGE, len(answers)))
                self.assertIn("could not be read", output.errtext)

    def test_a_wrong_number_or_another_host_is_refused_before_github_is_asked(self) -> None:
        rc, output = self.call("0")
        self.assertEqual((rc, self.asked), (EXIT_USAGE, []))
        self.origin.return_value = None
        rc, output = self.call()
        self.assertEqual((rc, self.asked), (EXIT_USAGE, []))
        self.assertIn("no 'origin' remote on GitHub", output.errtext)

    def test_save_app_reviews_and_show_offline(self) -> None:
        store = RequestStore(self.ws.state)
        folder = store.records / "req-example"
        request = dict(
            id="req-example",
            repository="projects/app",
            provider_origin="https://github.com/Alice-Example/app",
            base=PULL["base"],
            head=HEAD,
            local=False,
            include_untracked=False,
            patch_sha256=None,
            created_at_utc="2026-12-01T00:00:00Z",
        )
        store._write(folder / "request.json", request)
        args = ("7", "--save-to", "req-example", "--json")
        rows = (review(1, OLD, reviewer="greptile-apps[bot]"), review(2, HEAD))
        rc, output = self.call(*args, reviews=rows, comments=(comment(1),))
        self.assertEqual(rc, EXIT_OK, output.errtext)
        self.assertEqual(len(self.asked), 3)
        self.assertTrue(all("--method" not in command for command in self.asked))
        show = self.ws.argv("request", "show", "req-example")
        with mock.patch.object(onboard, "_gh", side_effect=AssertionError):
            rc, shown = run(show)
            self.assertEqual(rc, EXIT_OK, shown.errtext)
            self.assertIn("OLDER COMMIT", " ".join(shown.text.split()))
            self.assertIn("greptile-apps[bot]", "".join(shown.text.split()))
            saved = json.loads(run([*show, "--json"])[1].text)
        self.assertTrue(saved["hosted"].pop("saved_at_utc"))
        self.assertEqual(saved, {"hosted": json.loads(output.text), "request": request, "runs": []})
        self.assertEqual(saved["hosted"]["reviews"][0]["comments"][0]["path"], "src/a.py")
        self.assertEqual(json.loads((folder / "request.json").read_text()), request)
        original = store.hosted("req-example")
        for fields in ({"head": OLD}, {"base": OLD}, {"provider_origin": ""}, {"local": True}):
            store._write(folder / "request.json", request | fields)
            self.assertEqual(self.call(*args, reviews=rows)[0], EXIT_USAGE)
        store._write(folder / "request.json", request)
        self.assertEqual(
            self.call(*args, reviews=rows, pull=PULL | {"url": "https://example.com/moved"})[0], EXIT_USAGE
        )
        self.assertEqual(self.call(*args)[0], EXIT_USAGE)
        self.assertEqual(self.call(*args, reviews=(review(1, HEAD, url=None),))[0], EXIT_USAGE)
        self.assertEqual(store.hosted("req-example"), original)
        self.assertEqual(self.call(*args, reviews=(review(3, None),))[0], EXIT_OK)
        self.assertEqual(store.hosted("req-example")["reviews"][0]["scope"], "unknown")
        row = original["reviews"][0]
        damaged = [
            None,
            [],
            {},
            original | {"pull_request": {}},
            original | {"reviews": []},
            original | {"repository": "alice-example/other"},
            *(
                original | {"reviews": [row | fields]}
                for fields in (
                    {"url": None},
                    {"commit": 1},
                    {"scope": "current"},
                    {"comments": [{}]},
                )
            ),
        ]
        for bad in ("{", *map(json.dumps, damaged)):
            (folder / "hosted.json").write_text(bad)
            rc, output = run(show)
            self.assertEqual(rc, EXIT_USAGE)
            self.assertIn("req-example", output.text)
            self.assertIn("No attempts yet", output.text)
            self.assertIn("hosted.json", output.errtext)
            rc, output = run([*show, "--json"])
            self.assertEqual((rc, output.text), (EXIT_USAGE, ""))
            self.assertIn("hosted.json", output.errtext)

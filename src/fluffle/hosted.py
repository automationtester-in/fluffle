"""Read app reviews through gh. Only the separate Greptile command can post a comment."""

from __future__ import annotations

import json
import re

from fluffle import onboard
from fluffle.config import ConfigError

CURRENT, OUTDATED, UNKNOWN = "current", "outdated", "unknown"

# GitHub answers with whole comments. jq keeps the few fields used here, one JSON document on each line.
# A pending review is a draft that only its own author can read.
_PULL = "{state, head: .head.sha, base: .base.sha, url: .html_url} | tojson"
_REVIEWS = (
    '.[] | select(.user.type == "Bot" and .state != "PENDING") | '
    "{id, reviewer: .user.login, state, commit: .commit_id, submitted_at, "
    'url: .html_url, text: ((.body // "") != "")} | tojson'
)
# No line numbers: what they count depends on the commit and the side of the diff. The link opens the right place.
_COMMENTS = (
    '.[] | select(.user.type == "Bot" and .in_reply_to_id == null) | '
    "{review: .pull_request_review_id, path, url: .html_url} | tojson"
)


def _read(slug: str, number: int, part: str, fields: str) -> list[dict]:
    path = f"repos/{slug}/pulls/{number}{part}"
    paging = ["--paginate"] if part else []
    failed = (
        f"GitHub did not return pull request {number} of {slug}. Check the number, and with 'gh auth status' "
        "that the active account can read the repository. If both are right, try again later."
    )
    try:
        text = onboard._gh(["api", "--hostname", onboard.GITHUB_HOST, *paging, path, "--jq", fields], failed=failed)
        return [json.loads(line) for line in text.split("\n") if line]  # JSON text may hold other line breaks
    except onboard.GhError as exc:
        raise ConfigError(str(exc)) from None
    except ValueError:
        raise ConfigError(f"GitHub's answer about pull request {number} of {slug} could not be read.") from None


def pull_request_reviews(slug: str, number: int) -> dict:
    """The pull request, and each hosted reviewer's review of its newest commit, or else its latest review."""
    try:
        return _collect(slug, number)
    except ConfigError:  # it already says what to do, and is a ValueError itself
        raise
    except (ValueError, LookupError, TypeError):  # not JSON, or without the expected fields
        raise ConfigError(f"GitHub's answer about pull request {number} of {slug} could not be read.") from None


def _collect(slug: str, number: int) -> dict:
    reviews = _read(slug, number, "/reviews?per_page=100", _REVIEWS)
    comments = _read(slug, number, "/comments?per_page=100", _COMMENTS)
    # Last, so that after a push during these reads no review of the earlier commit is called the newest.
    pull = _read(slug, number, "", _PULL)[0]
    if not pull["head"] or not pull["base"] or not isinstance(pull["url"], str):
        raise ValueError("no newest commit")
    latest: dict[str, dict] = {}
    for review in reviews:
        found = [
            {key: comment[key] for key in ("path", "url")} for comment in comments if comment["review"] == review["id"]
        ]
        # GitHub also records a reply in a thread as a review, with no text and no comment that starts a thread.
        if review["state"] == "COMMENTED" and not review["text"] and not found:
            continue
        commit = review["commit"]
        scope = _scope(commit, pull["head"])
        row = {key: review[key] for key in ("reviewer", "state", "commit", "submitted_at", "url")}
        row |= {"scope": scope, "comments": found}
        kept = latest.get(review["reviewer"])
        if kept is None or _rank(row) >= _rank(kept):
            latest[review["reviewer"]] = row
    return {
        "repository": slug,
        "pull_request": {"number": number, **pull},
        "reviews": sorted(latest.values(), key=lambda row: row["reviewer"]),
    }


def _scope(commit: str | None, head: str) -> str:
    return UNKNOWN if not commit else CURRENT if commit == head else OUTDATED


def valid_snapshot(snapshot: dict) -> bool:
    """Check the fields used by both request show formats, including the claimed review scope."""

    def strings(row: object, *keys: str) -> bool:
        return isinstance(row, dict) and all(isinstance(row.get(key), str) and row[key] for key in keys)

    if not strings(snapshot, "saved_at_utc", "repository"):
        return False
    pull = snapshot.get("pull_request")
    if not strings(pull, "head", "base", "url", "state") or type(pull.get("number")) is not int or pull["number"] < 1:
        return False
    reviews = snapshot.get("reviews")
    if not isinstance(reviews, list) or not reviews:
        return False
    for row in reviews:
        if not strings(row, "reviewer", "state", "url"):
            return False
        if not all(
            key in row and (row[key] is None or isinstance(row[key], str)) for key in ("commit", "submitted_at")
        ):
            return False
        if row.get("scope") != _scope(row["commit"], pull["head"]):
            return False
        comments = row.get("comments")
        if not isinstance(comments, list) or not all(strings(item, "path", "url") for item in comments):
            return False
    return True


def _rank(row: dict) -> tuple[bool, str]:
    return row["scope"] == CURRENT, row["submitted_at"] or ""


def request_greptile(slug: str, number: int, *, post: bool) -> str:
    """Use an explicit target, never a repository-controlled remote, for the write."""
    if number < 1 or not re.fullmatch(r"[A-Za-z0-9-]+/(?!\.{1,2}$)[A-Za-z0-9_.-]+", slug):
        raise ConfigError("Pass OWNER/REPO and a positive pull request number.")
    url = f"https://github.com/{slug}/pull/{number}"
    if not post:
        return f"Would post @greptileai on {url}. Check app access and credits before adding --post."
    pull = _read(slug, number, "", _PULL)
    if (
        len(pull) != 1
        or not isinstance(pull[0], dict)
        or pull[0].get("state") != "open"
        or str(pull[0].get("url")).lower() != url.lower()
    ):
        raise ConfigError("Check the repository name and choose an open pull request. No comment was posted.")
    try:
        onboard._gh(
            [
                "api",
                "--hostname",
                onboard.GITHUB_HOST,
                "--method",
                "POST",
                f"repos/{slug}/issues/{number}/comments",
                "--raw-field",
                "body=@greptileai",
                "--silent",
            ],
            failed="GitHub did not confirm the comment.",
        )
    except onboard.GhError as exc:
        raise ConfigError(f"{exc} Check {url} for the comment before retrying.") from None
    return f"Posted @greptileai on {url}. Check GitHub for the result."

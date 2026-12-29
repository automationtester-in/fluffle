"""Read what hosted reviewers, such as the CodeRabbit GitHub App, posted on a GitHub pull request.

Read-only: it asks GitHub through gh and never starts a review. Each review is tied to the commit GitHub recorded
for it, so a review of an earlier commit is never shown as a review of the pull request as it is now.
"""

from __future__ import annotations

import json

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
    if not pull["head"]:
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
        scope = UNKNOWN if not commit else CURRENT if commit == pull["head"] else OUTDATED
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


def _rank(row: dict) -> tuple[bool, str]:
    return row["scope"] == CURRENT, row["submitted_at"] or ""

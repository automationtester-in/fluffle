# Fluffle dashboard

Use `fluffle dashboard --serve` for the live dashboard on loopback (port 8765 by default).
The terminal prints a per-launch access URL. With `--open`, the browser opens a private temporary
page that redirects to this URL, and the terminal prints only the address without its token. If your
browser blocks the redirect, stop the server and run `fluffle dashboard --serve` without `--open`.
Treat the access URL as a password. Anyone who has it can use the live dashboard until the server stops.
Use `fluffle dashboard` to write a read-only HTML snapshot to the state folder.
The live dashboard can start and stop reviews, stream logs, and open reports.
[User journeys](USER-JOURNEYS.md#shipped) · [Features](FEATURES.md#dashboard)

The live dashboard requires its random per-launch token on every page, API, report, and log
request. POST requests also require an exact same-origin `Origin` and `Sec-Fetch-Site: same-origin`.
Keep the access URL private. A user or program that obtains it can read reports and start reviews
until the server stops; restarting creates a new token. `fluffle dash --serve` prints the URL with
its token. With `--open`, the browser receives it through a private redirect file and the terminal
shows only the address, unless no browser could be opened; then it prints the full URL. A connection
that sends nothing for 30 seconds is dropped; the page polls for data and logs, so no request needs
to stay open longer.

## Completion notifications

In a browser that supports desktop notifications, choose **Notify when reviews finish** on the
live page and allow the browser prompt. The switch applies to this tab until you turn it off,
reload or close it. Snapshots cannot notify you. If permission is blocked, use the browser's
site settings to allow notifications and try again.

Each refresh compares the total number of recorded runs, including grouped attempts, across
all pages and filters. A single alert covers all new results since the previous refresh, including
failures and interruptions. It contains only the number of reviews that finished. The browser
may delay alerts in a background tab. Refusals with no run history entry produce no alert.

## Layout

A dark side rail holds the Fluffle wordmark and four links: **Overview**,
**New request**, **History** (saved review requests and finished standalone
runs), and **Profiles** (Provider setup). The rail marks the current view. On
a phone the rail becomes a top bar with a **Menu** button, the overview
columns stack, and controls are at least 44 pixels tall. The page follows
the system light or dark setting. **Skip to content** moves focus to the main
area without leaving the current view.

## Overview

The overview has three panels on the left and a quota column on the right.
**Active now** shows running and queued attempts with **Log** and **Stop**.
**Quota this hour** shows each profile's slots used against its local
hourly target, the next slot when the target is reached, running reviews,
and mapped repositories. An expanded repository list stays open when the page
refreshes. After **Check CodeRabbit sign-in**, the profile
also shows whether its sign-in was confirmed. Long repository names are
shortened with an ellipsis; hovering shows the full name, and the saved
request page shows it in full. The queue position is approximate and ranks reviews
waiting on the same profile by start time. Reaching the local hourly target
does not stop a review from being submitted when waiting is off, and
CodeRabbit can still refuse a submitted review.

Recent requests shows the five newest saved requests with their request
IDs. Needs attention links to each reviewer's latest failed, blocked,
incomplete, refused, or stopped attempt, and **Review options** opens the
request. Open an entry to jump to the saved request, with the
relevant attempt selected when the entry names a reviewer. Earlier
attempts remain in the request.

If a saved request record cannot be read or has the wrong shape, the dashboard
skips it, shows a warning naming its request ID, and continues to show other
requests and their available controls.

## Provider and repository setup

Until a profile exists, Provider setup opens above the overview with a note naming the
terminal path, `fluffle setup` then `fluffle add <repo>`, the same next step `fluffle setup`
prints. The forms below it replace the `fluffle add` step; `fluffle setup` still prepares
Docker and the runner image.

Open **Profiles** (Provider setup) to add a named CodeRabbit profile and set its local
hourly target. If this is your first live dashboard, choose the folder that
contains your Git checkouts. Fluffle writes the settings when you save the root.

Select the profile to get its login command. Run the command in a terminal and
choose the intended CodeRabbit account in the provider's sign-in page. The
terminal handles any fallback token or callback URL. Use **Check CodeRabbit
sign-in** to verify the selected profile when you return.

Enter a checkout under the configured root and select **Check repository**.
The dashboard shows the current mapping or a GitHub-based suggestion when
available. Select a default reviewer and save. You can change a mapping from
the same form. Settings changes from the dashboard take effect immediately.
Changing the configured state directory in `config.toml` requires a dashboard
restart so history and worker commands continue to use the same state. A
`--state-dir` or `FLUFFLE_STATE_DIR` override keeps taking precedence.
Changing the `context` setting in `config.toml` likewise requires a restart, unless a
`--docker-context` or `FLUFFLE_DOCKER_CONTEXT` override is active.
If `config.toml` disappears after the dashboard loaded it, setup is withheld and
saves are refused until the file is restored or the dashboard restarts; history and stop controls keep working.
GitHub ownership does not require a CodeRabbit account with the same name: choose
an existing CodeRabbit profile as the repository's default when the owner has no
matching CodeRabbit account. This can use CodeRabbit's free allowance for an
unmatched repository when eligible.
**Use checkout in new request** carries over the Git checkout. Choose the
reviewers for the request yourself.

## Finished standalone runs

The table shows reviews started outside saved requests, 25 at a time. Use **Previous** and
**Next** to move through the results. Search, filters and column sorting apply to the entire
history and return you to the first page. The count shows the visible range, matches and
total standalone runs. Refresh keeps your page when possible and follows a focused row
if new results move it to another page. While a full-screen report is open, the table
follows its **View** button so focus returns there on close. If the button disappears,
focus moves to the results count. Expanded evidence stays open across filters and page
changes until you collapse it.

The live dashboard filters, sorts and pages the history on the server. A refresh reads the run index
and the saved request records, but evidence and reports only for the 25 runs of the current page and
the open saved request, plus the newest run's evidence for the **Last run** note. With 5,000 finished
runs a refresh answers within one second, which a test checks. Attempts of
saved requests are sent with their result only, and in full for the request you have open. A
snapshot has no server, so it holds the whole history and pages it in the browser.

A run whose report or evidence was removed by `fluffle prune` shows **Report pruned** or
**Evidence pruned** instead, and its report link answers "report was pruned".

Open **View** for the raw report or
**Evidence** for the provider version, requested scope, coverage when reported,
and elapsed time. Live refresh keeps Evidence open and preserves focus on its
summary while the row stays visible. **Run again with same scope** uses the same repository
and profile, and reuses supported saved scope options such as `--base`, `--dir`, and `--agent`.
It reads the checkout at launch time. Older history entries without scope metadata use
CodeRabbit's default options; their button and confirmation say that default scope will be used.
The dashboard stores only supported scope flags, never credentials or arbitrary CodeRabbit arguments.

## Review requests

Select **New review request** to choose the repository and one or more reviewer profiles.
The checklist groups profiles by provider and shows each profile's free slots and next slot
when full. Choose a base revision for committed changes. Select **Review local edits against
saved HEAD** to review working-tree changes and disable the base revision field.
Select **Include untracked files** to include files that Git does not ignore.
Waiting is off by default. The selection summary shows which profiles have reached their rolling-hour target. By default
the request still asks CodeRabbit to review and records the provider’s result. Fluffle uses
the profiles you choose.

Add a PR-Agent attempt from the CLI with
`fluffle request add REQ --provider pr-agent --profile local`. The request page
shows its provider and profile, local diff evidence, log and retry action.
The reviewer picker starts CodeRabbit attempts.

Search review requests by repository, request ID, revision, run ID, provider,
profile, or result. Request and attempt links contain the private launch token and expire
when the server stops. After a restart, open the new URL and search for the saved request
or run ID. Open a request to see its saved revisions, patch
checksum when applicable, and every attempt, newest first. Local-edit requests show
saved HEAD as the revision used for the review. Each attempt shows
its provider, profile, result, and run ID. Expand **Read original report** to
read it on the same page, including reports from incomplete attempts. You can
keep reports open while other reviews are running. **Log** opens the attempt's
live or retained log when available. Polling preserves open reports and
evidence, keyboard focus, and report scroll position.

Use **Add reviewer to saved change** to select an account that has yet to
review this request. **Retry saved attempt** starts another run of the same
saved change on the same account. Both actions submit without waiting for the
local target. Retry becomes available after any required container cleanup
and while the reviewer has no active attempt. **Previous attempt** jumps to
the original run. **Set up a review of the latest checkout** opens a fresh form
for that repository. Choose the scope and reviewers before starting it.
**Stop run** applies to the selected attempt. The response separates whether Fluffle
recorded the stop request, whether Docker confirmed the stop, and the attempt's saved
status. A queued attempt is marked stopped without contacting Docker. For a running
CodeRabbit attempt, Fluffle records intent before contacting the Docker daemon saved for that
attempt. A running local PR-Agent attempt sees the request itself, so there is no Docker
confirmation. The worker records the final outcome.
**Stop outstanding runs** targets the request's active and queued attempts. If
the launch process exits before claiming an attempt, Fluffle marks it as failed.
If a worker dies during a CodeRabbit review, Retry becomes available after Docker confirms the old container is
gone. A local PR-Agent attempt can be retried at once. When `fluffle prune` has removed a request's saved input, the request shows **Input expired**
with the date. **Retry unavailable: input expired** and **Add unavailable: input expired** are
disabled, and the API refuses both with the same explanation. Its attempts, reports, and logs that
were kept stay readable. Use **Set up a review of the latest checkout** to review the code again. A read-only HTML snapshot lists saved attempts and links to the original
report files alongside it in the state directory.

## Acceptance checks

These are verified by tests; the live run is roadmap step 4.3.


- A CLI start appears in the dashboard under the same request ID, and the CLI
  can look up a dashboard request and all its runs. Older review IDs still
  resolve their original reports.
- Two CodeRabbit profiles can share one request. A quota refusal, stop, or
  failure on one profile leaves the other run and its report available.
- Stop responses distinguish accepted intent, Docker confirmation, and saved
  attempt status. Stop intent is persisted even if the Docker context cannot be
  read; grouped stops use the attempt's saved Docker target.
- Adding a reviewer after a branch moves uses the saved input. Retrying
  creates a new run ID under that same request.
- The live view supports keyboard navigation, visible focus, announced status
  changes, and long reports on narrow screens. Refresh keeps the selected run
  and log position. Snapshots remain read-only.
- The live dashboard stays on loopback. Every endpoint requires the per-launch token; POST
  actions also pass the Host check, `X-Fluffle` header, exact Origin, and same-origin Fetch Metadata.
  Render provider output as text and keep credentials and
  private source out of browser state beyond what the user needs to view.

[Request model](ARCHITECTURE.md#multi-review-requests) ·
[Roadmap](../ROADMAP.md)

## Review measurements

Setup shows the [review policy](SCANNERS.md) and latest available summary.
Expand the summary in a run's Report cell to inspect individual check outcomes,
durations, resource samples and validated findings. Missing samples are unknown.
Private evidence can contain file names. Keep exported dashboards private.

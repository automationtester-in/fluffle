# Fluffle user journeys

## Fluffle 0.0.1

| Journey | What the user does | What Fluffle shows |
| --- | --- | --- |
| Set up a repository | Open **Profiles** (Provider setup), add a CodeRabbit profile, sign in with the displayed terminal command, and map a local Git checkout. | The dashboard shows the selected profile, verifies its CodeRabbit sign-in, and saves the default reviewer for the checkout. |
| Use CodeRabbit for an unmatched repository | Map the checkout to an existing CodeRabbit profile when the GitHub owner has no matching CodeRabbit account. | Reviews use the selected profile and may use CodeRabbit's free allowance for unmatched repositories. Fluffle does not switch profiles automatically. |
| Review and inspect | Run `fluffle review REPO` or start a review in the live dashboard. Open the log while it runs and the report when it finishes. | One review ID, a live log, the result, and available evidence in dashboard history and `fluffle runs --json`. |
| Handle quota or choose another account | Use the mapped profile or explicitly pass `--profile NAME`. Add `--wait` to opt into waiting. | An hourly-target warning and the provider’s result, or a waiting state. The profile mapping changes only through configuration. |
| Stop a review | Select **Stop** or run `fluffle stop ID`. | A cancellation request for a queued review, or Docker's stop result and the retained log for a started run. |
| Review the latest checkout again | Select **Run again on current checkout** on a history row. | A fresh review on the same repository and profile using the checkout at launch time. |

[CodeRabbit CLI guide](CODERABBIT.md) · [Dashboard guide](DASHBOARD.md)

## Planned multi-review journeys

### Set up a provider profile

A developer adds a named profile for the provider and completes its setup.
CodeRabbit uses its existing login, PR-Agent needs an approved model endpoint,
and a hosted PR reviewer may require a GitHub App and repository enablement.
The CLI and dashboard identify which setup steps are required for the selected
repository. After setup, the developer can reuse the profile. Fluffle keeps its
credentials outside the checkout and reports.

A Git repository mapping identifies the checkout and its default reviewer.
Each provider profile has its own sign-in and eligibility, even when two
profiles are used for the same Git account or repository.

### Run several reviews in one go

A developer selects a repository and Git scope, then chooses two CodeRabbit
profiles or a mix of supported providers in the CLI or dashboard. Fluffle saves
the change, assigns one request ID, and shows each run under its own ID as it
queues, starts, or is refused. A full quota on one profile does not redirect
that run to another account or block eligible reviewers. The developer can
inspect an early report while the others run.

Each saved request covers one repository and change. Reviews of different
repositories can run in parallel under their own request IDs. To review a
new revision of the same repository, start a new request for that input.

### Collect and revisit results

A developer opens or searches for one request and sees all its attempts by
provider and profile on a page with a stable URL. They can read each report and inspect its evidence as
soon as it is available. An incomplete review still shows its findings.
Reused results are labelled. When hosted reviews are supported, Fluffle
will also show unverified revisions and evidence of any difference in input.

### Add another reviewer after changing branches

The developer opens a past request and chooses **Add reviewer**. Fluffle checks
the provider's eligibility against that request and runs it on the saved
change. If the input has expired or the requested provider needs a different
input, Fluffle explains the constraint. A developer who wants the current
checkout reviewed can start a new request.

### Recover from a failed run or collect an existing PR review

The developer retries a failed run on the same frozen change with the same
reviewer, preserving the earlier attempt. For a hosted review that already
exists, the developer imports it using an authorized profile. Fluffle links
the result and verifies its revision when the provider supplies enough
evidence. A hosted review with unknown revision is marked as unverified.

[Request view and acceptance criteria](DASHBOARD.md#review-requests) ·
[Roadmap](../ROADMAP.md#next-multi-review-requests)

# Roadmap

Fluffle runs reviews from a local Git checkout and keeps the evidence with the
result. The next product milestone is one request for a frozen change, with
multiple provider accounts and a traceable result for each run.

## Fluffle 0.0.1

- The release candidate implements named CodeRabbit profiles, per-profile
  quotas, batch scheduling and cancellation, CLI passthrough, and a local
  dashboard with live logs, history, report viewing, start, and stop.
- Private main at `8f8a0ab` passed 447 tests at 100% branch coverage. Hosted
  CI and Security passed, including Windows package installation. The
  candidate bundle and distributions matched their checksums.
- The scrubbed private source review completed with no findings after fixes.
  The private owner profile authenticated through Fluffle, returned repository
  usage and hosted PR threads, and reviewed both files in the latest candidate
  commit with no findings. Platform API and Verify require separate setup.
- Decide the canonical public repository and project URLs, configure PyPI
  Trusted Publishing, and get explicit approval for public visibility, release
  tagging, and publication. Refresh provenance and artifacts after any change
  to the frozen source. Publish from a fresh-history candidate with the project
  identity: the development history contains personal author addresses and
  tool co-author lines that fail the hosted PII history scan.
- **Release scope (owner decision, 3 Dec 2026).** 0.0.1 is the first public
  release and ships only after grouped requests are merged to main: the
  dashboard plus multi-account CodeRabbit must be production ready, and the
  dashboard must show the provider of each attempt under one request ID. Existing functionality, release checks, and
  user journeys are documented in the [release guide](docs/RELEASING.md),
  [CodeRabbit guide](docs/CODERABBIT.md), and [dashboard guide](docs/DASHBOARD.md).

## Next: Multi-review requests

1. **Frozen input and request storage implemented locally.** A request saves
   Git objects, resolved base and head, and a checksummed patch for local
   edits. Each attempt has its own run ID. Legacy report lookup still works.
2. **Grouped CLI and dashboard implemented (PR #8, open).** They share one
   coordinator for start, add, retry, and stop. The dashboard shows each
   attempt's provider and profile, and a request allows one active attempt per
   profile. Recovery checks the worker's PID and process start time, and
   confirms container cleanup on the daemon the attempt used. `fluffle setup`,
   CodeRabbit plan-limit handling, and remote-less `--uncommitted` reviews are
   included. PR #8 head `0cc681f`: the full gate passes 1,060 tests (2 skipped)
   at 100% branch coverage. A Fluffle review of `0cc681f` returned no findings.
   Earlier rounds on `84f9a25` found a PII identity-scan gap and a PowerShell
   quoting gap; both are fixed with regression tests.
3. **Complete grouped acceptance.** Get the required CI green on PR #8, merge
   it, and run one live two-profile request. On `0cc681f`, 21 of 23 hosted
   checks pass, including the Security workflow and the PII history scan. The
   two remaining checks are the macOS 3.11 and 3.13 jobs, which GitHub
   cancelled without assigning a runner on earlier attempts; they are queued
   again. Hosted macOS capacity, not the code, is the blocker. The second
   profile reviews this private repository on CodeRabbit's free allowance, so
   its findings only confirm Fluffle's mechanics. Then merge to main.
4. **Add a second provider through the same flow.** Promote PR-Agent after the
   pilot acceptance checks pass. Show which context each provider received,
   whether the run completed, available coverage, and whether the result was
   reused. Retain the provider's original output and usage where available.
5. **Pilot hosted PR reviews and Greptile.** Establish how each provider
   authenticates, reads or triggers reviews, reports coverage, and identifies
   the reviewed revision. Import existing results when supported. Enable
   hosted triggers once verified and authorized. Show any revision or scope
   mismatch alongside the result.

## Production readiness follow-up

- **Dashboard development.** The local dashboard supports first-run
  repository roots, CodeRabbit profile setup and sign-in checks, repository
  mapping, grouped reviewer selection, searchable request history, and inline
  original reports. Wire in a second provider after it passes the pilot.
  Keep automated synthesis out of this milestone.
- Dashboard review follow-up in `dashboard-overview` is still in progress. At
  `f3147df`, the branch is 64 commits ahead of private `main`. The full gate
  passes 971 tests at 100% branch coverage, Ruff, PII, Gitleaks tree/history,
  ShellCheck, and Bandit; two long-path tests skip on this platform. The commit
  fixes eight verified review findings: relogin option normalization, NUL path
  handling, stale-settings regression tests, recovery-test cleanup, hard-link
  portability, and async harness completion/timeout behavior. A completed
  review of this HEAD is still required. The attempt
  `20261206T215906Z-10004-04fe444523535662747f9bc487d2c16e` was refused before
  analysis because CodeRabbit review capacity was exhausted; it used no Fluffle
  slot. A retry after the provider reset is in progress. Public release remains
  gated separately on zero review findings, fresh green hosted checks, live
  two-profile acceptance, and owner approval.

- The installed wheel passed synthetic CLI and dashboard checks with two
  profiles, frozen local input, retries, cancellation, quota expiry, provider
  refusal, a timed-out Docker create, and recovery after daemon access returned.
  The live two-profile acceptance and hosted checks remain release gates.
- Both runner architectures built with CodeRabbit CLI 0.9.7 and passed the
  runner smoke test. The image isolates installer dependencies and caches
  package metadata and CI layers by architecture. In one before/after pass,
  cold builds took 80.27/27.23 seconds on arm64 and 123.04/169.27 seconds
  on native amd64. Warm builds took 1.40/1.64 and 26.53/27.14 seconds,
  respectively. Docker's reported image size fell from 129,420,767 to
  128,771,471 bytes on the arm64 host and from 471,206,427 to 469,067,687
  bytes on the amd64 host. The two Docker stores report size differently.
- Grouped retry can recover from an uncertain create on the original daemon by
  removing the old container or reserving its name. Plain-text provider failures
  without a structured refusal keep their quota stamp. Single live-checkout
  reviews depend on the source staying stable while the provider reads them.

[Dashboard behavior](docs/DASHBOARD.md#review-requests) ·
[User journeys](docs/USER-JOURNEYS.md#planned-multi-review-journeys) ·
[Request model](docs/ARCHITECTURE.md#multi-review-requests)

## In parallel: PR-Agent pilot

- A separate PR-Agent 0.51.0 image has passed offline checks for empty and
  missing patch inputs and a review without model credentials.
- With an approved model endpoint and a scrubbed patch, verify a completed
  result, malformed or missing output, model and credential failures, clipped
  coverage, outbound destinations, and reported usage.
- Compare a few known-defect and clean cases against CodeRabbit using the same
  frozen change. Record the context each received and review the findings
  manually. Once the pilot passes, expose an explicit provider and profile on
  the shared review command. A native PR-Agent command can expose
  provider-specific options. A native CodeRabbit command can retain
  `upstream` as an alias.
- [Pilot plan](docs/PR-AGENT.md) · [Reviewer research](docs/REVIEWER-RESEARCH.md)

## Later

- Keep cubic as a commercial fallback. Treat Greptile as a committed-change
  benchmark and Graphite as a candidate for hosted PR review. Evaluate other
  providers after validating two-provider comparisons.
- The dashboard shows where a review waits among the same profile's waiting runs.
- Add an opt-in notification when a review finishes.
- Add pruning for old logs, reports, and saved inputs. Define what remains
  readable in history after the input is removed. Verify a cached Git pack's
  digest before reusing it, and drop the entry when restoring it fails.
- Queue positions are ordered by start time. A waiting review can take a slot
  out of that order, so label positions as approximate or derive them from
  admission order.
- Support per-repository defaults for review scope, base branch, and selected
  profiles.
- Evaluate lower-footprint review execution. Prefer a secure remote Docker
  worker over removing container isolation; document phases, risks, and
  acceptance checks in [Remote and container-free execution](docs/REMOTE-EXECUTION.md).

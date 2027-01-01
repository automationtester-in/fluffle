# CodeRabbit CLI compatibility

Fluffle 0.0.2 pins CodeRabbit CLI 0.9.7 in the [runner Dockerfile](../src/fluffle/image/Dockerfile).
Run `fluffle --version` for the wrapper version and `fluffle coderabbit-version` for the CLI
installed in the image. The CI image jobs check the pin on Linux amd64 and ARM64. Update the pin,
this page, and the changelog together when evaluating a new CodeRabbit CLI release.

The image build downloads that release's own installer,
`https://cli.coderabbit.ai/releases/<version>/install.sh`, and refuses to run it unless its
SHA-256 matches `CODERABBIT_INSTALL_SHA256` in the Dockerfile. Bumping `CODERABBIT_VERSION`
therefore means recording the new installer's hash too. Read the new script, then hash it:

```bash
curl -fsSL https://cli.coderabbit.ai/releases/<version>/install.sh | sha256sum
```

A build with a stale hash fails at the `sha256sum -c` step with `FAILED`, before the script runs.
The release-specific installer is used instead of the top-level `install.sh` because the
top-level script changes with every CodeRabbit release, which would break every new image build.

## How Fluffle uses the CodeRabbit CLI

Fluffle is independent of CodeRabbit. It runs CodeRabbit's published CLI unmodified, inside a
container built on your machine. The image build runs CodeRabbit's official installer, which
downloads the pinned release from CodeRabbit and verifies its signed checksums. Fluffle does not
bundle, patch, or redistribute the CLI, and it publishes no runner image. Each review is the same
`coderabbit review` command you could run yourself, with Fluffle choosing the checkout, the
profile's sign-in, and the arguments.

Your use of the CLI and the service is governed by CodeRabbit's
[terms of service](https://www.coderabbit.ai/legal/terms-of-service), [privacy policy](https://www.coderabbit.ai/privacy-policy), and
[plan limits](https://docs.coderabbit.ai/management/plans). CodeRabbit's limits are the ones that
apply.

## Choose a CodeRabbit profile for a repository

GitHub ownership and CodeRabbit accounts are separate. If a GitHub owner has no
matching CodeRabbit account, map the checkout to an existing CodeRabbit profile
explicitly:

```sh
fluffle add path/to/repository --profile existing-profile
```

The mapping reuses that profile's CodeRabbit credentials. Use only accounts you are
entitled to use; CodeRabbit decides what each account may review. With `fluffle add`, a profile
name that is not configured yet creates a new profile. Fluffle never changes profiles
automatically. To move a repository that is already mapped, run
`fluffle map path/to/repository existing-profile`; that profile must exist. To choose a different profile for one review without changing the
mapping, pass `--profile NAME` to `fluffle review`.

## Browser login on a headless runner

Use a terminal with a TTY on the runner, such as `ssh -t RUNNER fluffle login PROFILE`.
The interactive CLI prints a fallback URL when it cannot open a browser. Open it in your browser,
approve access for the intended CodeRabbit account, and return the fallback token or callback URL
to the waiting CLI. Treat both URLs and the fallback token as credentials. Check the profile
afterwards with `fluffle status PROFILE`.

To replace a saved session, run `fluffle login PROFILE --relogin`. Fluffle runs
`auth logout` in the selected profile's container, checks that the saved login
is gone, then starts the browser sign-in flow. If logout fails or the session
remains, Fluffle stops before starting a new login.

The pinned CLI rejects agent-mode browser login inside a headless Docker container. Use the plain
interactive command for this flow.

## Run upstream commands

Pass the profile and upstream command to `fluffle upstream`. Put Fluffle options, such as
`--repo`, before the profile. Arguments after `--` go directly to CodeRabbit.

```sh
fluffle upstream team-a -- help
fluffle upstream team-a -- usage --agent
fluffle upstream --repo projects/app team-a -- verify --base main --agent
fluffle upstream --repo projects/app --write-repo team-a -- config --generate
```

Fluffle connects the terminal or pipeline to CodeRabbit and returns its exit code. With
redirected output, stdout and stderr stay separate. JSON and NDJSON output can go directly to
another process. The runner does not create a Fluffle review report for these commands.

The selected profile supplies CodeRabbit credentials. The runner uses a temporary home
unless you specify `--persist-home`. `auth login`, `auth logout`, and `auth org` save their
changes to the selected profile automatically. Repository mounts are read-only unless you
specify `--write-repo`. A mounted repository is available as `/repo`, including when you pass
a file path to CodeRabbit. Host tools, other directories, and other profiles stay outside
the container. Fluffle refuses `--api-key` here, because these arguments reach the `docker`
command line, and refuses a `--repo` that contains the state folder.

## Command coverage

| Upstream command | Fluffle route |
| --- | --- |
| `review` | `fluffle review REPO -- [CodeRabbit arguments]` applies Fluffle's review quota and stores the report. |
| `auth` | `fluffle upstream PROFILE -- auth ...`, or Fluffle's `login` and `status` commands. |
| `api`, `code`, `config`, `pullrequest`, `skills`, `stats`, `verify` | `fluffle upstream PROFILE -- COMMAND ...`. Use `--repo` for commands that need a checkout. |
| `completion`, `doctor`, `help`, `--version` | Forward through `fluffle upstream` for CodeRabbit output. Fluffle also provides its own completion, diagnostics, help, and version commands. |
| `usage` | `fluffle upstream PROFILE -- usage ...` or `fluffle usage PROFILE [--agent]`. |
| `update` | Update the pinned version in the Dockerfile and rebuild. The installed CLI inside a disposable image stays at that pin. |

CI compares this command routing with the pinned CLI's top-level help. Provider features can
depend on the account plan, connected repository, credits, and permissions. Fluffle review
history is available through `fluffle runs` and `fluffle logs`. The upstream `stats` and
`review findings` features only see upstream state available inside their own runs, and host
skill installation requires running the relevant installer in the host environment.

## Review scope and completion

CodeRabbit derives the selected changes from the mounted Git checkout. For comparisons,
record the base and head commits, the scope flags, and any additional context. If the
repository cannot be matched to an accessible CodeRabbit installation, local reviews
use the limited free behavior. Record that mode when comparing it with a connected
repository. [CodeRabbit CLI overview](https://docs.coderabbit.ai/cli/index.md)

A single `fluffle review` reads the live checkout. For local edits without an explicit
base or fetched `origin` branches, Fluffle pins `--base-commit` to HEAD. This applies to
`--uncommitted`, `--type uncommitted`, `--type=uncommitted`, `-t uncommitted`, and
`-tuncommitted`. With the short option, omit the equals sign. CodeRabbit CLI 0.9.7
treats it as part of the value and rejects `-t=uncommitted`. If you repeat `-t` or
`--type`, the last value determines the review scope, even when you mix the two forms.

Fluffle refreshes the pin after a quota wait, and the runner checks HEAD before it admits the review.
Keep the checkout stable while CodeRabbit reads it. Use
`fluffle request start ... --uncommitted` when retries or additional
reviewers must read the same inputs even if the source checkout changes.

Fluffle refunds its reservation when CodeRabbit reports a structured rate
limit before review starts. If a text-mode failure provides no structured
refusal, Fluffle keeps the reservation because it cannot tell how far the
provider got. Pass `--agent` for machine-readable review output.
Grouped request attempts always run in agent mode with the profile's saved sign-in;
API keys (`--api-key-file` or `FLUFFLE_CODERABBIT_API_KEY`) and other review options apply only to
`fluffle review` and `batch`. The runner reads a key from the read-only file named by
`CODERABBIT_API_KEY_FILE` and passes it to `coderabbit review --api-key` inside the container.

For managed reviews with `--agent`, Fluffle reads CodeRabbit's terminal event and keeps the
original process exit code and report. Plain-text reviews use the process exit code. The
history and dashboard distinguish these agent-mode outcomes:

- A `review_skipped` event for a scope with no changes means the review was skipped.
- `reused: true` identifies a prior result.
- A failed `outcome` or a positive `unreviewedFileCount` means the run is incomplete,
  even if findings arrived or the terminal event says `review_completed`.
- A severity gate that blocks a completed review appears as `blocked`.
- A failed `persistence` status prints a warning and leaves the review outcome intact.
  The original finding stream remains available in the Fluffle output.

If an agent-mode review exits zero without a recognized completion event, Fluffle records it
as incomplete and returns exit 1. The history entry preserves the original exit code.
[CodeRabbit agent-mode output](https://docs.coderabbit.ai/cli/agent-mode.md)

New runs include structured evidence in `fluffle runs --json` and the dashboard's Evidence
disclosure. The record includes the version and head observed inside the runner, the requested
scope and any resolved explicit base, the output format, and elapsed runner time. Agent-mode
records include the context and coverage fields CodeRabbit reports. A missing count remains
unknown. The raw report and original exit code remain available. Earlier runs have no evidence
record. The mount supplies repository context, including working tree changes selected by the
scope. The Git commit IDs identify the committed state, and the working tree can still change
while CodeRabbit reads it. The record does not infer connected or free mode when the CLI omits it.

A multi-review request retains each CodeRabbit profile's report and evidence
separately under its run ID. The dashboard groups the attempts under the saved
request. Hosted PR output read through `pullrequest` represents an existing
provider result. [Dashboard requests](DASHBOARD.md#review-requests)

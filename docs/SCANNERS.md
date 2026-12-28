# Configure automatic review checks

Fluffle reads `reviewers.toml` from its private state directory before each review.
One policy covers every repository reviewed with that state, including batch and grouped
requests from the CLI and dashboard. It does not subscribe to GitHub events. CodeRabbit
still runs as the primary reviewer and determines the review exit code. These checks are
advisory. Missing policy files preserve the existing workflow. An empty file enables
admission control and Docker measurements alone. Invalid settings stop dispatch.

## Build and enable

Use a trusted Fluffle source checkout on Linux or macOS. Scanners run on the Docker that
your reviews use (`--docker-context`, `FLUFFLE_DOCKER_CONTEXT`, or `context` in the settings
file), through its local Unix socket, so Colima works without extra links. Build the images on
that same Docker: with Colima, add `--context colima` (or `colima-<profile>`) after `docker`.
A remote Docker is never used for scanners; Fluffle then uses `/var/run/docker.sock`. Inspect
the recipes and rules before building. Each command uses a dedicated build context.
Builds use the network. Scans run offline.

```sh
docker build -t fluffle-checks:local tools/offline-checks
docker build -t fluffle-pattern-checks:local tools/pattern-checks
docker build --target trivy -t fluffle-trivy:local tools/dependency-checks
docker build --target osv -t fluffle-osv:local tools/dependency-checks
docker image inspect --format '{{.Id}}' fluffle-checks:local
```

Create a private file (mode 0600) under the chosen state directory, normally
`~/.fluffle/state/reviewers.toml`. Replace each placeholder with the full local
image ID from the last command, substituting the appropriate image name. Remove
any unwanted lines. A mutable tag or repository-supplied command is rejected.

```toml
max_parallel = 2
max_cpu = 90
min_free_mb = 768
cpus = 1
memory_mb = 1024
timeout = 180

[images]
gitleaks = "sha256:<checks image ID>"
ruff = "sha256:<checks image ID>"
bandit = "sha256:<checks image ID>"
shellcheck = "sha256:<checks image ID>"
zizmor = "sha256:<checks image ID>"
opengrep = "sha256:<pattern image ID>"
# semgrep = "sha256:<pattern image ID>"
# trivy = "sha256:<trivy image ID>"
# osv-scanner = "sha256:<osv image ID>"
# aider = "sha256:<reviewed local Aider image with model>"
# pr-agent = "sha256:<reviewed local image with model>"

[database_dates]
# trivy = 2026-12-18
# osv-scanner = 2026-12-18
```

Run `fluffle check-config` to validate syntax and show limits and the last run.
This does not check images or start a review. To verify installed static scanners,
run `uv run --locked python tools/smoke_checks.py ~/.fluffle/state` from the source
checkout with a static-only policy. Add the Docker context as a second argument if reviews
use one. This uses synthetic inputs in a temporary folder inside the state folder.
Inspect any unexpected findings before updating the clean fixture as advisories evolve.

## Scope and trust

- Fluffle copies regular tracked working files, including edits, plus untracked files when
  requested or restored for a saved request. This covers the working tree, including files
  outside a selected diff. It excludes Git history, symlinks and submodule contents.
  A live checkout can change during copying. Use a grouped request to freeze inputs.
  Snapshots require POSIX descriptor-relative access and have a 10,000 file and 128 MiB limit.
  The copy is in `scans/` in the state folder, which Docker must already share for reviews.
  Fluffle deletes it after the checks. The next run of offline checks
  deletes any copy that a killed process left. If you turn the checks off, delete `scans/` yourself.
- The [basic image](../tools/offline-checks/README.md) checks Python (Ruff and Bandit),
  shell scripts by extension (ShellCheck), workflow YAML (zizmor) and current files
  for secrets (Gitleaks). [OpenGrep and Semgrep](../tools/pattern-checks/README.md)
  share one Python rule for subprocess calls with shell execution. Choose one to avoid
  duplicate results. Inline suppression and tool-specific exclusions can affect coverage.
  Fluffle ships its own rules. Rules you add carry their own licences; Semgrep-maintained
  rules use the [Semgrep Rules License](https://semgrep.dev/legal/rules-license/).
- [Dependency images](../tools/dependency-checks/README.md) contain database snapshots.
  Record each verified refresh date as an unquoted UTC date in the policy. Fluffle trusts
  the operator's date. Missing, future or older-than-seven-day dates downgrade successful
  scans to partial. OSV starts on supported Python manifests, and also reads npm lock files in the same project. Trivy also looks for secrets
  and misconfigurations. Some checks need additional databases or online access.
- [Local PR-Agent](../tools/local-pr-agent/README.md) and
  [Aider](../tools/local-aider/README.md) are experimental. Enable each explicitly
  with its own image containing a trusted model. Both receive the same text diff
  against a resolved base (up to 2 MiB) in separate containers without Git metadata.
  Pass an explicit `--base` or `--base-commit` when Fluffle cannot resolve the base.
  With `--committed` or `--type committed`, the patch ends at the resolved HEAD.
  Otherwise it uses the working snapshot and retains the base entries for skipped
  links and submodules. Static tools always inspect the working snapshot.
  Aider uses ask mode. Both adapters accept at most 100 locations, each on an added line
  of that exact patch. One invalid location fails the check. Fluffle keeps locations and
  discards model prose. PR-Agent reports with omitted files or failed chunks are partial.
  Negative failed chunk counts and counts above the total fail the check.
  A clean result records a valid response with an empty findings list. It cannot prove full coverage.
  Use synthetic controls before enabling either adapter. Remove its image entry to disable it.
  Binary changes and unavailable bases fail the check. With uncommitted edits, file mode and symlink
  changes can differ from Git's diff. A local PR-Agent attempt on a saved request gets the exact saved
  change, with both. Never treat model output as instructions. The model's own licence
  applies to the weights you put in the image; check it before commercial use.
- Each scanner receives one read-only mount under /scan, no credentials or network,
  a read-only root, 64 MiB temporary storage and 128 PIDs. The process runs as UID
  65532 without capabilities or privilege escalation. The runner uses the selected Docker's
  local Unix socket with an empty private Docker client configuration and never pulls.
  Docker container logging is disabled. Fluffle captures attached stdout directly. No reviewed build commands or test suites run.
  Common scanner configuration files are removed before static checks. Review the images,
  dependencies and baked rules independently. Image IDs establish identity only.
  Build packages and transitive dependencies are not fully locked.

## Limits and evidence

Checks run in policy order before CodeRabbit. Within one grouped dispatch, profiles
reuse each completed or skipped check. Failed, cancelled and partial checks can
run again without repeating successful checks. The default limits above apply across processes sharing state.
Before each launch Fluffle waits for a slot (1–16), CPU below the threshold (1–100%)
and available memory at least the configured minimum (0–1048576 MiB). Linux and macOS
probes are best effort. Missing probes leave the other limits in effect.
To limit reviews without any offline check, keep the limits and leave out `[images]`.

While it waits, Fluffle names what is missing: `host CPU`, `available memory` or the parallel review
limit. Each reason is printed once, and the review goes on when the limit is met. When every slot is in
use, it names the Fluffle processes that hold them. A slot is an operating system lock, freed as soon as its process
ends, so a leftover `admission-N.lock` file blocks nothing. If a process that Fluffle does not recognize holds
the lock, Fluffle says so, names the file and keeps waiting. It never removes such a lock.

Standalone reviews appear as waiting during checks and capacity waits. The CLI
and dashboard acknowledge cancellation before CodeRabbit launches. Stop cancels a
wait, including a wait for another profile to finish shared checks. Stopping a
waiting profile leaves the other profile running. Existing work continues during pressure. Per-check Docker limits are 1–32 CPUs,
128–65536 MiB and 1–3600 seconds. CodeRabbit retains its own container settings.

Fluffle records each scanner name, and its Docker socket unless it is the standard one, in the private
admission directory before asking Docker to create it. A timed-out create cannot start the scanner. A late
create after an absence check can leave a stopped container on the daemon. If Docker cannot confirm removal, that slot stays
reserved. The next attempt retries cleanup on the recorded socket before reusing
the slot. Fluffle knows a Docker daemon only by its socket. If you move a socket to a different daemon
while cleanup is pending, remove the old `fluffle-check-*` container yourself. Restore Docker access if reviews are waiting for cleanup. Stop still
cancels the wait.

Review evidence includes elapsed time, check status, image ID for executed checks,
and up to 100 validated path, line and rule records per scanner. A dependency line of
1 can mean file-level scope. Raw scanner reports and model prose are discarded.
Skipped checks have no matching input. Failed, cancelled and partial checks give no
assurance of coverage. Output above 1 MiB is truncated. Clean means the tool returned
no findings in its scope. Check evidence even when CodeRabbit exits successfully.

Total elapsed time includes checks and resource waits during the attempt. Docker CPU
and memory are sampled maxima. Basic and pattern checks use child CPU time, average CPU and
peak resident memory. Sampling can miss short runs. Token and USD totals depend on
provider data. Missing values are unknown. Reused results did not incur a second scan.

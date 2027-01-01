# Fluffle user journeys

Each journey says what you do and what Fluffle shows. **Shipped** journeys work in the current
code; known issues are listed in [Features](FEATURES.md#known-issues). **Planned**
journeys are not built yet. The full command list is in [Features](FEATURES.md).

## Shipped

### 1. Set up the machine

One path from install to the first review: `uv tool install fluffle` (or `pipx install fluffle`),
`fluffle setup`, `fluffle add <repo>`, `fluffle review <repo>`. To run unreleased code,
install from a source checkout with `uv tool install .` (see the [README](../README.md#install)).
Run `fluffle` to see the same
order under **Get started** before you have a settings file.

1. Run `fluffle setup --check` to see what is missing, then `fluffle setup`.
2. Fluffle creates `~/.fluffle`, checks Git, `docker`, and the daemon, offers the install or
   start command for your system, and builds the runner image.
3. Setup ends with `Fluffle is ready. Next step: fluffle add <repo>` (or `fluffle review <repo>`
   once a repository is mapped).
4. `fluffle doctor` confirms Python, Docker, settings, and permissions.

If Docker is missing, the Homebrew install command includes `docker-buildx`. Follow the
plugin setup instructions Homebrew prints. On apt systems, Fluffle checks the local package
index and includes `docker-buildx` when it has an install candidate.

On Linux, when the apt-installed Docker daemon is not running, setup offers
`sudo systemctl enable --now docker`. When the daemon refuses your user, setup explains the
`docker` group: `sudo usermod -aG docker $USER`, then log out and back in (or `newgrp docker`)
and run `fluffle setup` again. After a dnf install, Podman needs no group; setup offers
`systemctl --user enable --now podman.socket` if needed and never `podman machine start`.

### 2. First run in the dashboard

1. Run `fluffle dash --serve --open`. Keep the printed URL private. Anyone with the URL can
   use the dashboard until you stop it. Each launch creates a new URL.
   Until a profile exists, **Provider setup** opens first and names the terminal path:
   `fluffle setup`, then `fluffle add <repo>`. The forms replace `fluffle add`;
   `fluffle setup` still prepares Docker and the runner image.
2. In **Provider setup**, choose the repository root, create a CodeRabbit profile, run the
   displayed sign-in command in a terminal, and select **Check CodeRabbit sign-in**.
3. Map a local checkout to its default profile.

Result: the dashboard shows the profile, its sign-in state, and the checkout's default reviewer.

### 3. First run in the terminal

1. `fluffle add ~/code/app`. On first run Fluffle creates `~/.fluffle/config.toml` with the
   checkout's parent folder as `root`.
2. Fluffle reads the GitHub owner of `origin` through `gh` and proposes a profile named after
   it. Confirm, then sign in when asked. With `--yes`, it skips the sign-in and prints the
   command to run.
3. No GitHub remote, or no matching account: `fluffle add ~/code/app --profile NAME`. For a remote on
   GitLab, Bitbucket or another host, `fluffle add ~/code/app` says so and prints this command.

### 4. Review the current checkout

1. `fluffle review ~/code/app --uncommitted --dry-run` to see the container command.
2. `fluffle review ~/code/app --uncommitted` (or `--base main`, `--dir src`, and other
   CodeRabbit options).
3. `fluffle runs --last 5`, then `fluffle logs ID`.

Result: one run ID, a live log while it runs, the report, and evidence in
`fluffle runs --json` and the dashboard.

### 5. A busy profile

- **Default:** at the hourly target Fluffle warns and still submits. If CodeRabbit refuses
  under its plan limit with a structured refusal (add `--agent` to ask for one), the run is
  recorded as `rate_limited` with the reset time, and the local slot is refunded. A plain-text
  refusal keeps the local slot and may have no reset time.
- **`--wait`:** the host waits for a free slot; the dashboard shows the approximate position.
- Fluffle never switches profiles on its own. CodeRabbit's limit applies to the account.

### 6. A repository with no matching CodeRabbit account

Map it to an existing profile with `fluffle add REPO --profile NAME`. CodeRabbit may apply its
free allowance; the result says what CodeRabbit reviewed.

To change the settings later: `fluffle map REPO PROFILE` moves a repository to another profile,
`fluffle unmap REPO` removes its mapping, `fluffle profile add` and `fluffle profile set-limit`
manage profiles, and `fluffle root set FOLDER` follows a moved repositories folder.

### 7. Send one saved change to several profiles

1. `fluffle request start ~/code/app --base main --profile team-a --profile team-b`, or
   **New review request** in the dashboard.
2. Fluffle saves the Git objects (and a checksummed patch with `--uncommitted`), assigns one
   request ID and one run ID per profile, and runs the attempts. The command waits until
   all attempts finish and prints JSON. Add `--detach` to get the terminal back, then check with
   `fluffle request show REQ`.
3. Read any finished report while others run: the request page in the dashboard, or
   `fluffle logs RUN_ID`.

With [repository defaults](../README.md#repository-defaults), you can omit the configured
profiles and base on the CLI. Use `--profile` to replace that list for one request.

For local edits, run `fluffle request start . --uncommitted --profile team-a`, or select
**Review local edits against saved HEAD** in the dashboard. Fluffle saves HEAD as the base.

### 8. Add a reviewer after switching branches

`fluffle request add REQ --profile team-c`, or **Add reviewer to saved change** on the request page. The new
attempt reviews the saved change, not the current checkout.

### 9. Retry or stop an attempt

- Retry: `fluffle request retry REQ RUN_ID` or **Retry saved attempt**. A new run ID links to the old one.
  If the worker of a CodeRabbit attempt died, Retry waits until Fluffle confirms the old container is gone.
  A local PR-Agent attempt can be retried at once.
- Stop: `fluffle request stop REQ [RUN_ID]` for all attempts or one; `fluffle stop ID` for a
  single review. For a CodeRabbit attempt the dashboard shows "Stop requested" until Docker confirms. A local
  attempt has no such confirmation and shows its final status when it ends.

### 10. Review the latest checkout again

Select **Run again with same scope** on a history row. It checks the current checkout, then
reuses the recorded scope options and profile. The dashboard stores only supported scope flags,
never credentials or arbitrary CodeRabbit arguments. Older history entries without scope metadata
run with CodeRabbit's default options.

### 11. Many reviews at once

Write a jobs file (one `<repo> [--profile NAME] [CodeRabbit options]` per line) and run
`fluffle batch jobs.txt --jobs 4`. Ctrl+C cancels waiting jobs and stops running ones. The
summary lists each job's exit code.

### 12. Account housekeeping

- `fluffle status --show-account` shows which CodeRabbit account each profile uses.
- `fluffle login PROFILE --relogin` replaces a saved session.
- `fluffle usage PROFILE` shows CodeRabbit's allowance.
- `fluffle upstream PROFILE -- auth org` and other allowlisted CodeRabbit commands.

### 13. Share or keep a snapshot

`fluffle dashboard` writes a read-only `dashboard.html` index in the state folder. It links to the
report files by relative path, so keep them next to it if you move it. It contains
private repository names and results; keep it private.

### 14. Restore an archived review input

Export an encrypted archive with `fluffle archive export --include-requests` and a recipient
file. Verify it with `fluffle archive verify`. Use `fluffle archive show` to read a saved report
or `fluffle archive restore` to recreate the saved checkout in a new directory. See the
[archive guide](ARCHIVE.md) for the full commands.

### 15. Free disk space

Run `fluffle prune --dry-run` to see what is older than 30 days, then `fluffle prune` (or
`--older-than 2w`) to delete it. The table shows what was found, removed, and kept, and why.
History stays: `fluffle runs` still lists every review, `fluffle logs ID` says when a report
was pruned, and a saved request whose input was pruned shows "Input expired" with Retry and Add
disabled. To keep replayable inputs, export an archive with `--include-requests` first and pass
it with `--archive`; Fluffle then deletes only inputs the verified archive holds.

### 16. Run a review on an enrolled worker

After an administrator [enrolls the worker](REMOTE-EXECUTION.md), use `fluffle worker prepare`
to freeze the inputs. Submit the request to a profile permitted by the worker's SSH key.
Query the same run ID with `fluffle worker status` and fetch the result after it finishes.
The worker pilot still needs live two-profile acceptance on a separate host.

### 17. Set up review checks once

Build the desired [scanner images](SCANNERS.md), save their IDs in the private
state directory and run `fluffle check-config`. Check the policy and latest measurements
when adding a repository. Start reviews normally. Once five similar reviews have
completed, look for the [estimate](FEATURES.md#pre-run-estimates) before dispatch.
If capacity is low, Fluffle explains
the wait. Stop cancels it. Read the short summary and expand dashboard evidence to
see findings or missing coverage. Remove an image entry to disable that check.

### 18. Compare two providers on a saved change

After a CodeRabbit request, configure the [offline PR-Agent adapter](PR-AGENT.md#local-policy-adapter).
Run `fluffle request add REQ --provider pr-agent --profile local`. Open the request
in the dashboard and compare the checkout and patch evidence. A retry uses the
same provider and profile. Stop signals the running check.

### 19. See what review apps said about a pull request

Run `fluffle hosted REPO PR`. For each app that reviewed the pull request on GitHub, you see its review, the
number of comments, a link, and whether it was posted on the newest commit or an older one. Nothing is started
and no quota is used. [Details and limits](FEATURES.md#reviews-posted-by-apps).

For a saved request with the same GitHub repository, base and head, add `--save-to ID`.
Read the snapshot later with `fluffle request show ID`, even when offline. An unknown revision
stays unknown. Saving again replaces that snapshot.

### 20. Ask Greptile to review a pull request

With the app already authorized, preview the target with `fluffle greptile OWNER/REPO PR`.
After checking the account and credits, add `--post` to post a comment on the open PR.
Use `fluffle hosted REPO PR` later to check which commit received the review.

## Planned hosted providers

### Set up a provider profile

You add a named profile for a provider and finish its setup. CodeRabbit uses its existing
login, PR-Agent needs an approved model endpoint, and a hosted PR reviewer may need a GitHub
App and repository enablement. Fluffle keeps every credential outside the checkout and reports.

Plan and acceptance criteria: [roadmap milestone 0.2](../ROADMAP.md#milestone-02-a-second-provider).

[Features](FEATURES.md) · [Dashboard guide](DASHBOARD.md) · [CodeRabbit guide](CODERABBIT.md)

# Security policy

## Report a vulnerability

Use GitHub's **Report a vulnerability** option on the repository's Security tab.
Do not open a public issue for a vulnerability. Use the private advisory form above.
Conduct reports use the same form (see [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)).

Include the affected version, platform, command or endpoint, and the impact you observed.
Use placeholders for repository names, paths, and profile identities. Keep credentials
and source excerpts out of public issues. The latest release receives security fixes.

Report issues in the CodeRabbit service or CLI to CodeRabbit.

## Data and trust boundaries

- Fluffle stores profile credentials, logs, and reports under its private state directory.
  Anyone who can read that directory can access the stored files. Keep it under your private
  user profile, including on Windows.
- CodeRabbit receives review input and can include source excerpts in its output. Review your
  organization's data policy, CodeRabbit's [terms of service](https://www.coderabbit.ai/legal/terms-of-service) and its
  [privacy policy](https://www.coderabbit.ai/privacy-policy) before using it on private repositories.
- The dashboard is a local loopback service. Keep it on the machine running Fluffle and avoid
  publishing its pages, logs, or screenshots with live data. Every request requires a random
  per-launch token; POST requests also require the expected `Origin` and
  `Sec-Fetch-Site: same-origin`. The URL printed without `--open`, and the URL opened by `--open`,
  carry this bearer token. Keep that URL private: anyone who obtains it can read reports and start
  reviews until the server stops. Restarting the server creates a new token.
  `--serve --open` passes only a temporary redirect file URL to the browser launcher and prints the
  address without the token; if no browser opens, it prints the full URL instead, with a reminder to
  keep it secret. Keep your temporary folder private. The browser can retain the
  dashboard URL in its history. A connection that sends nothing for 30 seconds is dropped.
- Review containers protect your machine from the CodeRabbit CLI. They do not limit what the CLI
  sends to CodeRabbit, and they have network access.
- Before a review, an upstream command or a saved request uses a checkout, Fluffle checks that
  its Git metadata belongs to it. It rejects shared object stores listed in `objects/info/alternates`
  and checks a linked worktree’s registration in the common Git directory. See the
  [checkout requirements](docs/FEATURES.md#reviewing-the-current-checkout) for other restrictions.
  Fluffle sets `GIT_ALLOW_PROTOCOL` to an empty string on the host and in the runner so Git cannot
  fetch missing objects over any transport.
- Git config inside a reviewed checkout is untrusted: `.git/config`, `config.worktree`, the files
  they include, and the same files of every populated submodule at any depth, whether its Git
  directory is under `.git/modules/` or is the submodule's own `.git` folder. Your Git installation,
  system and global config, and environment are trusted. Fluffle's host Git calls and the runner
  override the settings that make Git start a program: `core.fsmonitor`, hooks, the pager, askpass
  and credential helpers, transports, signature programs (`gpg.program`, `gpg.ssh.program`,
  `gpg.x509.program`, with `log.showSignature` off), and automatic maintenance. They also disable
  filter drivers and textconv commands defined in the checkout's or a submodule's own config. The
  overrides are environment settings, so Git applies them to the Git commands it starts inside
  submodules too. Fluffle reads submodule config files; it never runs `git submodule foreach`.
  The runner refuses a checkout whose own config, or a submodule's, sets an external diff command
  (`diff.external` or `diff.<driver>.command`) or cannot be read. Fluffle needs Git 2.31 or newer
  for this. Git LFS and other drivers from your global config still run inside the runner when
  CodeRabbit runs Git there.
- Once the installed `fluffle` command has started, it does not run files from the current folder, which
  can be a reviewed checkout. The Python helpers it starts leave the current folder off their import
  path, and on Windows it turns off the lookup of programs such as `git` and `docker` there. This does
  not cover:
  - `python -m fluffle`, which makes Python itself import from the current folder.
  - A `PATH` or `PYTHONPATH` of your own that includes the current folder (`.` or an empty entry).
  - How your shell finds `fluffle`. Windows `cmd.exe` looks in the current folder first, so inside a
    checkout you do not trust, use PowerShell or the full path to `fluffle`.
- `fluffle review`, `fluffle upstream --repo`, and grouped requests refuse a checkout that contains
  the state folder, because the runner would mount every profile's sign-in and API key files with it.
- Settings come from `--config`, `FLUFFLE_CONFIG`, or `~/.fluffle/config.toml`. Fluffle does not
  discover a settings file in the current directory. Earlier versions of the settings are kept in
  `backups/` next to the settings file (`~/.fluffle/backups/` by default) with owner-only modes.
  Fluffle does not change the permissions of a `backups` folder that already exists. If you keep
  settings elsewhere next to one, make sure other users cannot write to it: they could replace or
  remove the backups.
- `fluffle setup` creates the default `~/.fluffle` with mode 0700. Fluffle also creates state
  directories and files with owner-only modes on first use, and rewrites `dashboard.html` atomically
  as a private file. `dashboard.html` contains repository names and results.
- The runner image starts from `debian:bookworm-slim` pinned to its multi-architecture index
  digest. When building the image, it downloads the installer for the pinned CodeRabbit CLI
  release and refuses to run it unless its SHA-256 matches the one recorded in the Dockerfile. The
  installer then verifies the release's signed checksums. Debian packages come from apt at build
  time and follow Debian's signed archive, not a pin. CI builds the image on its ephemeral runner
  without a shared layer cache and never pushes it.
- CodeRabbit containers run with memory, CPU and process limits (4 GiB, 2 CPUs and 1,024 processes
  by default, set by `[runner-limits]` in `config.toml`; `"none"` turns a limit off). They cap each
  container, so they protect a Docker VM only when it has more than the limits allow, and rootless
  Docker enforces them only with delegated cgroup controllers. See
  [sizing](README.md#container-resource-limits).
- A review API key from `--api-key-file` or `FLUFFLE_CODERABBIT_API_KEY` reaches the container as a
  private (0600) file in an owner-only folder under the state folder's `secrets/.api-keys/`, mounted
  read-only and removed when the review ends, fails, or is interrupted. It is not in the `docker`
  command line, `docker inspect`, the run index, evidence, or logs. A hard kill (SIGKILL) can leave
  the folder behind; the next review removes leftover key folders older than an hour whose process
  is gone. Inside the container,
  CodeRabbit receives the key as `--api-key`, so on a Linux host other local users can see it in
  the container process's command line while the review runs; `review` and `batch` print a warning
  there. The browser sign-in flow avoids this exposure. Fluffle refuses a key typed as `--api-key`
  or `--api-key=VALUE` in `review`, `batch` jobs files, `login`, and `upstream`, before any container
  starts. Refusal does not undo typing it: the key may already be in shell history, the jobs file, or
  a process listing, so replace it.

If a credential leaks, revoke it with the provider, sign in again, and remove the exposed
material from any shared Git history or copies.

## Optional scanners

Treat [scanner images and databases](docs/SCANNERS.md) as trusted software. Review
their recipes, upstream releases, signatures where available, transitive packages,
model provenance and database age before enabling them. Do not point private state
inside a reviewed checkout. Check findings before acting. Neither a clean result nor
a local image ID proves safety. No offline scanner receives the Docker socket.

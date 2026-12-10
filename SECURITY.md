# Security policy

## Report a vulnerability

Use GitHub's **Report a vulnerability** option on the repository's Security tab. That form is not
enabled yet (roadmap 3.2). Until it is, open a public issue that asks the maintainer for a private
contact and contains no details of the problem. Do not describe a vulnerability in a public issue.
Conduct reports use the same route (see [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)).

Include the affected version, platform, command or endpoint, and the impact you observed.
Use placeholders for repository names, paths, and profile identities. Keep credentials
and source excerpts out of public issues. Fluffle has not published a release yet. After the first release, the latest release receives
security fixes.

Report issues in the CodeRabbit service or CLI to CodeRabbit.

## Data and trust boundaries

- Fluffle stores profile credentials, logs, and reports under its private state directory.
  Anyone who can read that directory can access the stored files. Keep it under your private
  user profile, including on Windows.
- CodeRabbit receives review input and can include source excerpts in its output. Review your
  organization's data policy before using it on private repositories.
- The dashboard is a local loopback service. Keep it on the machine running Fluffle and avoid
  publishing its pages, logs, or screenshots with live data. It checks the `Host` header and a
  fixed action header but does not authenticate local users: any user or program on the same
  machine that can reach its port can read reports and start reviews on your profiles. Use it only
  on a machine where you are the only user.
- Review containers protect your machine from the CodeRabbit CLI. They do not limit what the CLI
  sends to CodeRabbit, and they have network access. Git runs inside the container on the
  reviewed checkout, so repo-local Git settings apply; review only checkouts you trust.
- A `profiles.conf` in the current directory is used automatically. Do not run Fluffle from
  inside a checkout you did not write.
- The first `request start` or `fluffle dash` can create the state folder with default
  permissions. Run `fluffle setup` first so it is created private. `dashboard.html` contains
  repository names and results.
- The runner downloads CodeRabbit's installer when building the image. The installer verifies
  the pinned CLI release's signed checksums. The download still relies on the vendor's
  installer URL, and the Debian base image uses a version tag.
- A review API key passed with `--api-key` is on the `docker` command line, so it is visible to
  processes running as the same user and in `docker inspect` while the review runs. The browser
  sign-in flow avoids this.

If a credential leaks, revoke it with the provider, sign in again, and remove the exposed
material from any shared Git history or copies.

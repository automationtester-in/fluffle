# Security policy

## Report a vulnerability

Use GitHub's **Report a vulnerability** option on the repository's Security tab.
Do not open a public issue for a vulnerability. Use the private advisory form above.

Include the affected version, platform, command or endpoint, and the impact you observed.
Use placeholders for repository names, paths, and profile identities. Keep credentials
and source excerpts out of public issues. The latest published release receives security fixes.

Report issues in the CodeRabbit service or CLI to CodeRabbit.

## Data and trust boundaries

- Fluffle stores profile credentials, logs, and reports under its private state directory.
  Anyone who can read that directory can access the stored files. Keep it under your private
  user profile, including on Windows.
- CodeRabbit receives review input and can include source excerpts in its output. Review your
  organization's data policy before using it on private repositories.
- The dashboard is a local loopback service. Keep it on the machine running Fluffle and avoid
  publishing its pages, logs, or screenshots with live data.
- The runner downloads CodeRabbit's installer when building the image. The installer verifies
  the pinned CLI release's signed checksums. The download still relies on the vendor's
  installer URL, and the Debian base image uses a version tag.
- A review API key passed as a command-line argument can be visible to processes running as
  the same user. The browser sign-in flow avoids passing a key as an argument.

If a credential leaks, revoke it with the provider, sign in again, and remove the exposed
material from any shared Git history or copies.

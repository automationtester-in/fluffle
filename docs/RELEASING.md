# Release Fluffle

Fluffle builds a Python wheel and source distribution with the uv build backend.
GitHub hosts the source and release notes. PyPI distributes the `fluffle` command.

## Validate a release locally

From the repository root, install uv, gitleaks, and ShellCheck, then run the checks below.
Point `FLUFFLE_PII_DENYLIST` at a private list of identifiers before tagging a release.

```bash
uv lock --check
uv sync --locked
uv run --locked python scripts/check.py --mode full
uv run --locked python scripts/check_pii.py --history
sh scripts/test-hooks.sh

release_dir="$(mktemp -d)"
uv build --out-dir "$release_dir"
uv run --locked twine check --strict "$release_dir"/*
uv tool run --isolated --from "$release_dir/fluffle-0.0.1-py3-none-any.whl" fluffle --version
uv tool run --isolated --from "$release_dir/fluffle-0.0.1.tar.gz" fluffle --help
```

Use the current package version in the artifact names. Inspect both archives for the MIT license
and the runner assets under `fluffle/image`. Review the source archive for configuration files,
credentials, reports, and other local state. Scan the Git history that will actually be shared
and review the file list and commit metadata before publishing. Use a
GitHub-provided no-reply email for contributor commits if your normal Git email is private.
The history scan checks author and committer fields with the same rules as file contents. Addresses
that the owner has approved for publication go in the repository variable
`FLUFFLE_PII_ALLOWED_EMAILS` (comma-separated), or in the same environment variable for a local scan.
Keep them out of tracked files.

## Track candidate provenance

Keep a checksums file and source commit ID with the bundle and distributions.
Verify that the outgoing bundle contains only the intended public history and
that the unpacked source and packaged runner assets match the candidate.
Record exact-SHA test, platform, and live acceptance evidence separately from
the artifacts. Documentation edits also change the source tree. A README edit
can change wheel metadata. Rebuild and verify artifacts whenever source
changes, and rerun checks that depend on the changed contents.

The repository is public. Publication stays on hold until the owner approves the exact commit
and version. Follow the order in [ROADMAP.md](../ROADMAP.md#milestone-001-first-release): fixes,
then publishing setup (package URLs, repository settings, changelog), then candidate checks on one
SHA, then approval. Any source change after
candidate checks start, including a docs change, restarts them.

Workflows pin every action to a full commit SHA and check out code without persisting the
workflow token. Keep both when you update a workflow; Dependabot updates the pins.

CodeQL runs in the Security workflow and is free for public repositories, which upload
results to GitHub code scanning. Analysing a private repository needs a GitHub Code Security
or Advanced Security licence, with Code Security and code scanning enabled for the repository;
then set the repository variable `FLUFFLE_CODEQL_UPLOAD` to `true` to upload its results. Dependency review runs only when the repository
variable `FLUFFLE_DEPENDENCY_REVIEW` is `true`, on public and private repositories
alike. Set it on a repository whose dependency graph is enabled. A private
repository also needs GitHub Code Security or GitHub Advanced Security for the
review to run; without it, the job fails instead of skipping.

For release-candidate acceptance, confirm that CI and Security pass on the candidate commit,
including the Windows package installation. Clone the repository into an isolated checkout and
run `fluffle add` with temporary configuration and state to verify GitHub owner detection. Then
run the live two-profile checklist in roadmap step 4.3 and record the results privately. Check
applicable account-scoped CodeRabbit commands separately with the intended profile. Record which
commands succeeded and which need a repository installation or additional access. Dependency
review runs only on pull requests with the opt-in variable set, so its absence on a tag run is
expected.

## Publish an approved release

1. Confirm the PyPI project name. Check that the source, issue tracker, changelog and
   documentation links in `[project.urls]` still work. Verify the same links appear in
   the wheel’s `METADATA` and the source distribution’s `PKG-INFO`.
2. Confirm GitHub private vulnerability reporting is on. Configure the protected `pypi` environment
   and register the repository, `publish.yml` workflow, and environment with PyPI Trusted Publishing.
3. Confirm the quality, platform, image, package, and security jobs pass on the commit to release.
   Update the changelog. With the owner's recorded approval for this commit and version, tag it
   `v<version>`. The workflow checks that the tag matches
   the installed package version.
4. Manually dispatch **Publish to PyPI** against the tag. The workflow builds and validates the
   archives and reruns CI and the security workflow against the tag before the publishing job
   receives an OpenID Connect token. A GitHub release alone
   does not run the publishing workflow.
5. Install the released package in a clean environment with `uv tool run --isolated --from
   fluffle==<version> fluffle --version`. Check help and the bundled runner before announcing the
   release.

See [uv's packaging guide](https://docs.astral.sh/uv/guides/package/) and
[PyPI Trusted Publishing](https://docs.pypi.org/trusted-publishers/).

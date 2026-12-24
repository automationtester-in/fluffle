# Offline vulnerability databases

The [policy guide](../../docs/SCANNERS.md) gives the build and activation commands.
The Dockerfile pins the Trivy 0.69.3 and OSV-Scanner 2.7.1 image indexes by digest.
Only the build retrieves data. Trivy stores its vulnerability database under
`/opt/trivy/db`. OSV uses a synthetic Python requirement and npm lock file to populate
`/opt/osv/osv-scalibr/PyPI/all.zip` and `/opt/osv/osv-scalibr/npm/all.zip`, so projects that
mix Python and JavaScript work. Other ecosystems and the Trivy Java database
are outside this fixture. Check partial or failed scans before relying on results.

Refresh at least weekly. Rebuild both targets with `--no-cache` in this directory,
check the upstream source and Trivy metadata, confirm the OSV download completed,
and record the verified snapshot or download date in UTC. Test the new image IDs
and dates in a temporary policy using the synthetic controls in the guide. Replace
the private settings only after validation. Retain the previous IDs for rollback.
Do not advance a date without refreshing the corresponding image. Database contents
change independently of the pinned scanner binaries.

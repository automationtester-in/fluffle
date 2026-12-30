# Private review archives

An archive records review reports, retained logs, evidence, run history and
grouped request metadata. Local snapshots of GitHub app reviews (`hosted.json`) are excluded.
For requests captured with saved Git inputs, the archive can also preserve the pack and patch for offline replay. Keep archives outside the
repository.

```bash
fluffle archive export /path/to/new-archive
fluffle archive verify /path/to/new-archive
```

Use a private destination. Fluffle writes a versioned manifest with a size and
SHA-256 for each file. Verification checks the files against the manifest. The manifest proves
that the files match it, not who wrote it: anyone who can change the files can change the
manifest too. Use `age` encryption and a private destination when that matters. Reports and
run evidence can contain source excerpts and the CodeRabbit account's email address, so treat
an archive as private. Some
old runs have a report and profile label but lack an exact revision, account
identity, or saved input. The checkout at the original path and today's profile
login do not establish what the old run used.

## Encrypted backups

Install the `age` executable to create or read encrypted archives. Store the
identity separately from the archive and keep a recoverable copy of both. An age
recipient file contains the public encryption recipient.

```bash
fluffle archive export /path/to/reviews.tar.age --recipient-file /path/to/recipients.txt
fluffle archive verify /path/to/reviews.tar.age --identity-file /path/to/identity.txt
fluffle archive show /path/to/reviews.tar.age RUN_ID --identity-file /path/to/identity.txt
```

Use `--include-requests` at export time when you want offline replay. Git packs
can include reachable history beyond the reviewed change, and patches, reports
and logs can contain private source. The archive excludes credential homes,
Docker context keys, and live process state. It contains private review data and
belongs in trusted storage.

`archive show` opens a report without restoring live state. For local reports it uses
the archived run index, including entries with older report filenames. Use `--artifact log`
or `--artifact evidence` to read the other saved artifacts.

## Prune after archiving

`fluffle prune --archive PATH` verifies the archive before it deletes saved inputs. Add
`--identity-file` for an encrypted archive. A request's saved input is deleted only when the
archive holds its `objects.pack` (and `changes.patch` for local edits) with the same SHA-256 and
size; otherwise prune keeps it and reports "not in archive". Export with `--include-requests` so
the archive holds inputs at all, together with each request's `request.json`. Prune marks the
live request record with `input_expired_at`; an archive exported before pruning keeps the record
as it was, so it can still restore that input.

## Recreate the saved input

```bash
fluffle archive restore /path/to/new-archive REQUEST_ID /path/to/new-checkout
```

For an encrypted archive, use the encrypted file as the first argument and add
`--identity-file`. Choose a new destination. Fluffle verifies and restores the
saved Git input in isolation, then copies the recreated checkout. It does not
run a review as part of restore. A new provider run can return different findings
even when the saved Git input is identical. Replay honors the saved repository's
`.gitattributes`, including line-ending rules, and ignores host Git attributes. Local-edit capture refuses
indexes whose skip-worktree or assume-unchanged flags could hide edits.

# Remote Docker reviews

Fluffle can freeze a local Git request and submit it to an enrolled Linux worker.
The worker runs the existing CodeRabbit container with its own review profile.
It keeps the attempt and result on disk independently of the SSH connection.
For a personal backup of fetched results, use the [archive commands](ARCHIVE.md).

## Prepare the worker

Use a dedicated Linux user and a local rootless Docker context. Build the Fluffle
runner with `fluffle --docker-context rootless setup` on that machine. Obtain
the full image ID with `docker --context rootless image inspect fluffle:local
--format '{{.Id}}'`. Pin the resulting `sha256:…` ID in the SSH command below.
Each image update needs a new approved ID. Create an admin-controlled Fluffle
configuration and private state directory. For each allowed profile, authenticate
from the admin session with `fluffle --docker-context rootless worker login
PROFILE --image IMAGE_ID`. Use the same configuration and state directory for
provisioning and serving. Assign each reviewer account to one worker. Create a private
temporary checkout directory on a filesystem separate from worker state and give it a size limit
or quota. Pass that directory as `--checkout-root`. Expanded Git objects and checkouts can consume
more space than the submission limit. A full checkout filesystem leaves job state writable.
Worker commands that serve reviews require `--checkout-root`. Add it to existing forced commands
before upgrading the worker.
A worker with old-format settings (`profiles.conf`) needs its forced command changed after the
upgrade, not before. Stop accepting submissions, upgrade Fluffle, run
`fluffle --config /etc/fluffle/config.toml --docker-context rootless setup --yes` as the worker
account, then point `--config` in the forced command at `config.toml`. The conversion writes
`config.toml`, a lock file and `backups/`, so that account needs write access to `/etc/fluffle` while
it runs. The conversion also opens the old file's lock, which sits beside the real file:
`profiles.conf.lock`, or `NAME.lock` beside the file that `profiles.conf` links to. If another account
owns that lock, give the worker account read and write access to it, for example with an ACL, and leave
the owner unchanged so that account can still save. Setup also rebuilds the runner image, which then
needs a new approved ID. Before you accept submissions again, check the converted file, remove that write access, and make the administrator the
owner of `config.toml` and `backups/`, with read access to `config.toml` for the worker account.
Monitor free space on both filesystems along with the review queue.

Use a dedicated OpenSSH client key. On the worker, install only its public key
with `restrict` and a forced command. For example, the command portion of the
`authorized_keys` entry can look like this:

```text
restrict,command="/opt/fluffle/bin/fluffle --config /etc/fluffle/config.toml --state-dir /var/lib/fluffle/state --docker-context rootless worker serve --worker-id worker-example --allow-profile team-a --image IMAGE_ID --checkout-root /mnt/fluffle-checkouts"
```

Append the client's public key to that entry. Provision the account, paths and
file ownership for your installation. Keep the Docker socket and worker state
under the worker account's control. The client key receives access to the
Fluffle protocol and its allowed profiles. A separate admin session provisions
credentials. The worker's administrator can see submitted source and credentials,
so enroll only machines you trust with both.

Use OpenSSH with a directly reachable address or OpenSSH reached over a private
network such as Tailscale. Verify the server host key out of band and put it in a
dedicated known-hosts file. Use absolute paths without whitespace, quotes, percent
signs or `${...}` expressions for the SSH key and known-hosts file.
Use the installed OpenSSH server for this integration
so its forced-command and forwarding restrictions apply. A host key change
requires deliberate verification before updating the pin. Use a new worker ID
for a replacement worker that has a different run store.

## Submit a review and fetch its result

```bash
fluffle worker prepare . --base main
# For local edits, use: fluffle worker prepare . --uncommitted

endpoint=(--host worker.example.com --user fluffle-worker --port 22
  --identity-file /Users/you/.ssh/fluffle-worker
  --known-hosts-file /Users/you/.ssh/fluffle-known-hosts
  --worker-id worker-example)

fluffle worker submit RUN_ID "${endpoint[@]}" --request-id REQUEST_ID \
  --profile team-a --send-history
fluffle worker status RUN_ID "${endpoint[@]}"
fluffle worker fetch RUN_ID "${endpoint[@]}"
# To stop a running attempt: fluffle worker stop RUN_ID "${endpoint[@]}"
```

Use the request ID and run ID printed by `prepare`. To submit the same frozen request
to another profile, omit the run ID. Fluffle prints the new run ID to standard error
before connecting. A submission explicitly permits the reachable Git history and any local
patch to reach the worker. Pick an enrolled machine accordingly. The client
records the submission route and digest before transfer. If the connection drops,
query its status and resend the same IDs and profile if the worker did not record
it. A repeated submission returns the recorded attempt even during a Docker outage. If the
server accepts the input but cannot launch the worker process, it reports `queued`. A status
request tries to launch it again. Once you know the previous outcome, omit the run ID again
to start a new attempt.

Fetched reports, logs, evidence and result metadata are published under
`remote-runs/` in the client's private state. The worker validates frozen inputs
and uses its own profile credentials and quota ledger. A worker crash can leave
an outcome unknown. The client keeps that attempt available for reconciliation. A status check records a failure
if the worker exited before dispatch. A failed Docker startup probe also records a failure.
The worker binds cancellation and fetched artifacts to its own attempt and discards the staged
submission when the job settles.
If a review may have started, keep checking status
until the worker confirms the outcome and Docker cleanup. Fetch waits for that confirmation.
The pilot caps one submission at 20 MiB of raw Git input and one fetch at 90 MiB
of artifacts. Larger results stay available to the worker administrator. Remote
reviews refuse symbolic links with absolute targets or targets containing a `..` component.

## Pilot acceptance

Run one committed request through two separately authenticated profiles on a
configured worker. Confirm that a dropped client connection leaves the run
retrievable, a repeated submission does not spend another slot, and Stop reports
the terminal outcome. Check that a changed host key blocks the connection and
that the dedicated key cannot open a shell or forward traffic. Confirm checkout filesystem
exhaustion leaves worker state writable. Keep the synthetic
tests and the results of this live check distinct.

### Live result

The two-profile pilot passed on a Linux VM with rootless Docker and a restricted
OpenSSH account. Both profiles started the same committed change. A fresh connection
retrieved the first report after the submitting client exited. Submitting the same
run ID again returned that run and the ledger showed a single admission. Stopping
the other run progressed from `stopping` to `stopped`. The SSH client rejected a
different host key, and the server refused shell access and port forwarding.
Filling the separate checkout filesystem left the worker's state directory writable.
This exercise covered client disconnects. It did not simulate loss of the VM.

### k3s Jobs evaluation

Keep the Docker worker for now. A [Kubernetes Job](https://kubernetes.io/docs/concepts/workloads/controllers/job/)
can start a replacement Pod even when a previous Pod already submitted a review.
Setting `backoffLimit: 0` and `restartPolicy: Never` reduces retries but cannot guarantee
one provider charge. A Pod-local ledger or report disappears with that Pod.

Before adding a backend, store admission and attempt records outside the Pod, keyed by
worker and run ID. A replacement must reconcile the previous attempt before it can
submit again. Keep reports on durable storage with a separate, bounded checkout volume.
Give a Pod only its assigned profile and avoid mounting a host Docker socket.
Test Pod loss before admission, after submission and during report publication.
For each case verify the quota count, Stop result and report availability from a new
client. Keep the backend deferred until these checks pass on a cluster.

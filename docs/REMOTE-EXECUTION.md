# Remote and container-free execution

## Outcome

Reduce the CPU and memory load of running parallel reviews on a developer
machine, while preserving per-profile credential isolation, provider-specific
runtime control, review evidence, and reliable stop and recovery behavior. The
roadmap entry is in [ROADMAP.md](../ROADMAP.md#later).

## Recommendation

Evaluate remote Docker workers first. Fluffle already records a Docker context
for each grouped attempt and uses that context during stop and recovery. A
worker reached through an explicit Docker `ssh://` context could reuse the
existing hardened runner image and move container memory and CPU away from the
client. Ship the frozen request input to a private worker directory; do not
mount a live client checkout over a remote daemon. Keep each profile's login on
the worker, and return the log, report, and evidence under the original run ID.

Treat container-free execution as a separate, opt-in research path. It removes
the current container boundary and exposes the reviewer process to the host
user's files and credentials unless a stronger OS sandbox is designed. Pursue
it only if measurements show remote workers do not address the actual resource
problem and a provider-neutral, testable isolation boundary is available.

## Options

| Option | Benefits | Main costs and risks |
| --- | --- | --- |
| Remote worker over SSH | Moves runtime load off the client; keeps the existing pinned image and container hardening; can host CodeRabbit and later provider images. | Requires worker enrollment, secure input transfer, image/runtime management, worker-side profile setup, and recovery after SSH or worker failure. The remote daemon must see transferred data and its own credential storage. |
| Container-free local processes | Avoids Docker VM and container startup overhead; can run provider CLIs directly. | Drops current filesystem, privilege, and credential boundaries. Needs per-profile OS identities or equivalent sandboxing, private per-run homes, process-tree cancellation, host-side quota locking, and separate installation/version management for each reviewer. |

The CodeRabbit CLI stores runtime state under its home directory. The runner
currently uses a temporary home per run; container-free mode must preserve
that behavior without making one profile's credentials readable by another
process. Existing per-profile quota locks run inside the container and would
need a safe host-side replacement. Parallelism is already limited by Fluffle's
batch and profile scheduling, so the expected savings must be measured rather
than inferred from removing a container.

## Proposed phases

1. **Measure and specify.** Benchmark current parallel reviews on representative
   machines and set CPU, memory, startup-time, and throughput targets. Confirm
   which review data may leave the client. Define a worker trust model, data
   retention, and whether only locally initiated jobs are in scope.
2. **Prototype explicit remote Docker.** Use a user-configured SSH Docker
   context. Transfer the frozen Git pack and patch, verify their digest on the
   worker, run the pinned hardened image there, and return logs, reports, and
   evidence with the same run ID. Keep quota decisions on one authoritative
   side so a run cannot be charged twice.
3. **Harden lifecycle and recovery.** Inject SSH disconnects, worker restarts,
   partial transfers, unavailable daemons, and delayed container creation.
   Stop and retry must target the same worker and preserve the saved request.
   Credentials and private paths must not enter logs, evidence, or client
   state.
4. **Consider Tailscale discovery.** If explicit SSH workers pass acceptance,
   optionally list tailnet peers as suggestions. Discovery must never enroll a
   peer or start a review by itself. Require explicit worker configuration,
   host-key verification, and owner confirmation before use.
5. **Revisit container-free execution.** Only prototype it if the measured
   remote-worker option does not solve the resource constraint. Keep it
   disabled by default and label its isolation level in run evidence.

## Acceptance checks for remote workers

- With no worker configured, current local behavior is unchanged.
- A worker is explicitly enrolled with a pinned SSH host key. A changed key
  blocks execution until re-approved.
- Only the frozen request pack and patch are transferred. The worker verifies
  their checksums before invoking the existing runner image.
- Profile credentials remain on the worker. No token or credential file is
  transferred or included in client logs, reports, or evidence.
- The quota is enforced once by a clearly documented authority, including
  concurrent client requests.
- Stop and recovery use the worker selected for that attempt and preserve its
  run ID. Failure injection covers disconnection, worker restart, partial
  transfer, and unavailable remote Docker during cleanup.
- Tailscale discovery is suggestion-only and never triggers enrollment or
  review execution.
- Synthetic checks are labeled synthetic. At least one real two-profile
  request runs on an explicitly configured worker before the feature is called
  operationally verified.

## Acceptance checks if container-free mode is pursued

- It is opt-in and records `isolation: host-process` in run evidence.
- A process cannot read another profile's credentials, SSH files, or paths
  outside the frozen checkout. Prove this with OS-level sandbox tests; file
  permissions alone do not count as a sandbox.
- Each run receives a private, temporary home; repository input stays
  read-only; Stop terminates the complete process tree; and temporary state is
  removed after completion.
- Quota and run state remain correct under concurrent processes and crashes.
- Benchmark the same pinned reviewer version against Docker and adopt the mode
  only if measured resource or latency gains justify its security and support
  costs.

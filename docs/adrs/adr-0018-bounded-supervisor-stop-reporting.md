# Architectural decision record (ADR) 018: bounded supervisor stop reporting

## Status

Proposed. The decision is implemented on the issue #111 branch; accept this
record when that work merges. It builds on
[ADR 001](adr-0001-graceful-supervisor-restart.md) and uses the priority table
of [ADR 015](adr-0015-fault-priorities-in-the-journal.md).

## Date

2026-12-12.

## Context and problem statement

A graceful stop waits for every running compiler group before the supervisor
exits, and its unit carries `TimeoutStopSec=infinity` so that systemd never
kills a token owner while work is unaccounted (ADR 001). The wait has no end by
design, but it also had no voice: a stop held open by a compile that never
finishes looked the same as a stop that was about to complete. An operator saw
`systemctl restart` hang, with nothing at warning priority and nothing in
`build-limits-status` to say why.

## Decision outcome

Keep the infinite stop timeout and bound what the stop reports, not how long it
waits. Nothing is killed, cancelled or exited because a stop is slow.

The stop is staged from the one configured drain timeout:

- **Draining.** From the first stop request until one drain timeout has passed:
  a normal graceful stop, reported to nobody.
- **Slow.** From one drain timeout: the supervisor writes a warning line and a
  `stop_progress` record with `stop_stage` = `slow`.
- **Blocked.** From five drain timeouts: the same report at error priority with
  `stop_stage` = `blocked`.
- Once slow, a report repeats every `min(60, drain timeout / 2)` seconds, so the
  journal shows the stop is alive and how long it has waited.

The line names counts only (running, draining and server-drain groups and the
held tokens), never a request or group identifier. The status document gains a
top-level `stop_stage` field with the values `none`, `draining`, `slow` and
`blocked`, and `build-limits-status` leads with a line for a slow or blocked
stop. The values are also the closed `stop_stage` token vocabulary of the
metrics schema, with a `stop_seconds` duration beside it.

`buildlimits.stop_bounds` defines the blocked-stage factor and the cap on
report intervals. `tests/test_stop_bounds_contract.py` defines the start-up and
adapter margins and checks these deployment contracts:

- The successor's `TimeoutStartSec` is the drain timeout plus 60 seconds for
  bounded manager queries and local set-up.
- An adapter that finds no supervisor must outlast that start-up by at least a
  further 60 seconds, so a restart gap never fails a build.
- The first warning is the drain timeout, which precedes the adapters' default
  patience, so the operator hears of a slow stop before a waiting build gives
  up.

## Options considered

- **A finite `TimeoutStopSec`.** Rejected: systemd would kill the supervisor
  with groups running, and the token it owns would be returned to the pool
  while its compilers still ran, so admission would over-commit the host.
- **Cancel the running groups after a deadline.** Rejected: a graceful stop is
  chosen so that admitted builds finish. Cancelling them turns a slow stop into
  failed builds, which the immediate stop (`SIGINT`) already offers on request.
- **Report only in the journal.** Rejected: an operator who runs
  `build-limits-status` first sees no sign of the stop, and a query cannot find
  a state that is only a line of prose.

## Consequences

- A stop can still last as long as its longest compile. The report makes that
  visible; it does not shorten it. An operator who cannot wait sends `SIGINT`.
- The watch starts at the first stop request, graceful or immediate. A stop
  that follows an unhealthy pool failure without a stop request is not watched;
  the unhealthy state is already reported at warning priority.
- A change to the blocked factor or the report interval is one change to
  `stop_bounds` and its contract test, not a change to the supervisor. A new
  stage also changes the stage vocabulary, status, metrics, the queued reply
  and the journal priority table.

A stage transition reports immediately, even between scheduled reminders.
Journal write failures cannot change admission or cancel a graceful stop.
Queued replies carry an optional `stop_stage` field so adapters can name the
stop in subsequent heartbeats while continuing to wait. Ordinary queue frames
omit that field.

The managed template at df12-ansible commit
`4aa8c3d17f819fdd0f0fc1ff7fe9a5ad1f388b7f` uses an infinite stop timeout. The
local bounds tests cover the defaults and documented contract. They do not
qualify a managed host or its configured adapter patience. Before deployment,
verify the selected template revision, rendered stop and start timeouts, and
`BUILD_LIMITS_UNAVAILABLE_SECS` together. The adapter window must cover the
configured start budget plus its margin. This remains a deployment
qualification step until the downstream package pin includes this change.

The initial stop announcement and the periodic journal write both tolerate an
unavailable diagnostic stream. Queue updates use the watch's current stage,
including position updates after arrivals or cancellations. Journal reports
precede waiter notifications. Queue progress uses non-blocking socket writes. A
stalled connection is disconnected through the existing failed-reply path,
allowing the adapter to retry without holding up other requests or reports.
Partial writes also disconnect, so a subsequent frame cannot follow a truncated
frame. Running compiler ownership remains subject to ordinary accounting.

Failed queue replies are cancelled as one batch before publishing surviving
positions. A mixed queue of 2,000 waiters with 1,000 failures previously
emitted 1,499,500 position notifications in the cleanup turn. The batch emits
1,000. The regression measures notification work directly instead of depending
on host speed. Cascading send failures are drained before another pool event
can launch a child. Cancellation of a running group still retains its token
until ordinary accounting proves the group has drained.

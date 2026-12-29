# Architectural decision record (ADR) 023: compiler progress

## Status

Accepted.

The original progress decision was accepted on 2026-12-26. The sampled
launch-time estimate was accepted separately on 2026-12-27. Use one reporter
per invocation and measure elapsed time with a monotonic clock. Joint adoption
for #139 remains subject to review and integration checks. The companion
adoption is tracked in
[agent-helper-scripts #347](https://github.com/leynos/agent-helper-scripts/issues/347).

## Date

2026-12-26

## Context and problem statement

A silent compiler command may be waiting for admission, checking a cache or
compiling. A standalone wrapper can see only the invocation. Operators
recognize the existing prefixes and tune the interval in their environment.

## Decision

Use one reporter per invocation. Each producer reports only facts it observes.
The in-process event carries a stage, a display label and whole elapsed seconds
from a monotonic clock. The queue position and explanatory notice are optional.
An absent position differs from zero. Omit unsupported stages entirely.

- A waiting pulse describes the current wait. A queued reply supplies the
  latest number ahead. Restarting and busy notices explain retries once per
  reason and invalidate the position. Retries preserve elapsed wait time.
- Admission ends waiting and starts an active interval. Only an accompanying
  notice produces immediate output. An independent wrapper starts its active
  interval when it launches the command. A standalone observer may estimate
  that instant from monotonic samples, as accepted on 2026-12-27.
- An active pulse means the invocation is still outstanding. Preserve the
  historical words "still compiling" for compatibility. Neither actual compiler
  execution nor a cache outcome can be inferred.
- Finished means a result arrived, including non-zero and signal results.
  Cancelled means local interruption. Failed means the adapter could not obtain
  a result. These terminal observations are silent.

For standalone progress, use the last sample that confirmed the wrapper was
still running before the compiler replaced it. If the observer missed the
wrapper, use the first sample that confirmed the compiler was running. The
first choice can overstate elapsed time and the second can understate it.
Scheduling delays leave the error unbounded in either direction. This estimate
is acceptable for a human-readable heartbeat only. Do not use it for admission,
accounting or timeout decisions. The adapter still measures from admission.

Use human-readable standard error only. Keep the active prefix
`[rustc-heartbeat]` and the queue and retry prefix `[build-limits]`. The
standalone wrapper may print wall time alongside its pulse. Its current
[diagnostic](https://github.com/leynos/agent-helper-scripts/blob/797b32599308176a047ddacb00791fcd8581af3f/notdeadyet)
and the adapter share the active prefix and crate identity. No consumer
requires a versioned wire format. Do not parse the prose for control decisions.

The adapter takes the first finite positive interval from
`BUILD_LIMITS_HEARTBEAT_SECS`, `RUSTC_HEARTBEAT_SECS`, then 45 seconds. Bound
the result to 0.1–86,400 seconds to avoid busy polling and timeout overflow.
The standalone wrapper uses only the legacy variable. Schedule one pulse per
interval from the last wake, without replaying missed pulses.

## Consequences

The adapter owns reporting in managed builds. Nested admitted tools execute
directly. Never chain the standalone wrapper around the adapter as it can add
its own cache. Use either producer independently. The companion change in #347
proposes `RUSTC_HEARTBEAT_OWNER=external` for installations retaining the
script as a pass-through. Only use that mode with a script that implements it.
Buildlimits needs no setting to own reporting.

Render at most 128 printable label characters. Submit at most one outstanding
write to borrowed standard error on a daemon thread. While that write is
pending, retain at most three one-time notices for delivery after it. Drop
additional pulses and notices over the bound. A stopped reader can still lose
diagnostics, including a final notice at shutdown. The writer owns no compiler,
token, lease or admission socket. All stderr writes use the same worker.
Caller-supplied renderers run on that worker using the same bounded queue, so a
stalled formatter cannot hold admission or compiler-result handling open.
Accepted formatting can remain pending at exit. The built-in bounded renderer
stays on the observation path. No additional observer, journal record or
subprocess is registered. Keep errors and ordinary compiler streams on their
original paths.

Include `progress_dropped` in the existing `adapter_finished` summary for
admission attempts. Count rejected progress lines, short writes and write
errors known at finalization. Saturate at `MAX_COUNTER`. A silent transition
offers no line. Pending writes and any later failures remain unknown. Read the
count without taking the writer lock so a signal can finalize metrics during
submission. Never include a label, path or error text in this count.

Offer terminal admission errors before finalizing the CLI summary. Count a line
rejected because the 50 ms budget expired before submission under the fixed
cause `diagnostic_budget`. A timeout after acceptance leaves the result
unknown. Failures before admission processing have no admission summary.

When losses are known, include `progress_loss_cause` in the same summary. Use
the most frequent fixed cause, resolving ties by declaration order. Publish the
count and cause together so an interrupt cannot read them from different
updates. Omit the cause when no loss is known. Keep restart attempts in
`restart_retries` so repeated refusals need no extra diagnostic writes.

Use `adapter_lifecycle.observe_progress` around the adapter's admission retry
loop. It observes keyboard cancellation and failure while `adapter_signals`
restores handlers. The adapter finalizes metrics on exit from this scope. A
fatal signal can interrupt the writer while it holds its own lock. Finalize the
summary directly and reproduce the signal without rendering a progress event or
submitting another write. Nested tools bypass this scope.

Record each physical busy or restart refusal. Limit its human notice to one per
kind per invocation. Backoff wakes at pulse deadlines without making early
requests. A ready reply also checks whether a pulse is due. Terminal adapter
diagnostics share the bounded writer and allow it up to 50 ms to finish before
exit.

For a matched checkout set `BUILDLIMITS_PROGRESS_WRAPPER` to the absolute path
of the companion `notdeadyet` and run
`python -m pytest tests/test_progress_transport.py` in the project environment.
This opt-in fixture checks standalone pulses and external ownership. The latter
also runs the adapter through the wrapper with a full stderr pipe, an inherited
lease and a scripted supervisor using the real admission ledger. Its opt-in
systemd case uses a real supervisor to check token and lease lifetime while the
adapter's stderr remains full. Neither fixture contacts a deployed service.

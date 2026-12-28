# Architectural decision record (ADR) 028: recovery decisions and host effects

## Status

Ratified on 2026-12-26 under #151 for issue #143, subject to review and landing
the independent #104 and #111 fixes.

## Context

The drain watch previously asked for rendered status to decide whether to
advise operator intervention. Recovery in turn asked the watch whether a stop
was safe. This made presentation changes part of recovery control and made a
poll difficult to reproduce without a running supervisor.

## Decision

Use one transaction cell with immutable state and one recovery-owned
retained-drain clock. The drain probe requests invalidation through a reset
callback on release. Recovery records the remaining count on idle and
accounting ticks and retires the clock when an automatic transaction loses its
premise. The watch owns permission to use the cache. Admission owns grants and
tokens throughout. Neither the status reader nor the outcome recorder writes
any of these facts.

The transaction constructor accepts an initial snapshot for replay.
`Transaction.commit` publishes completed observations. Commands return a typed
acceptance result and the caller projects the response afterwards. Root
verdicts return their next clock value. Stale-warning policy returns a decision
and the driver records its announcement and writes the journal. Internal status
keeps raw fault text, with escaping applied once by the renderer. The single
`completed_state` function returns both the next state and any failed attempt
needed for reporting.

The supervisor serializes requests, drain observations and recovery ticks. An
operator request applies the existing refusal rule. The automatic trigger uses
the existing starvation predicate. Both take the hold upon opening. The driver
renews the hold on every active tick, including backoff. A late cached grant
blocks stop even after an earlier observation permitted it. Observations during
backoff can interrupt an existing roots grace period without spending a retry.
Only a due attempt can start a new grace period.

A due tick selects at most one synchronous operation. The driver owns it until
it returns an accepted, pending or failed result. No second poll can interleave
with that call. The plan carries the state on which the operation was
authorized. Only feedback advances the phase.

1. Write the barrier. A failed write precludes a stop.
2. Recheck cached movement and roots grace. Reassert the barrier before
   queuing stop. A refused stop backs off with the barrier in place.
3. Wait for the ledger to drain and obtain positive stopped-and-empty
   evidence. Live or populated observations wait. Unknown accounting backs off.
   A queued job alone proves nothing about emptiness.
4. Clear the barrier before requesting start. A failed clear prevents the
   request. Acceptance triggers a fresh reachability probe before cache
   composition resumes. Retry exhaustion preserves the denial deadline and
   terminal fault.

If attribution returns all retained tokens before an automatic stop, retire
without stopping. A failed retirement restores the barrier before retry. Every
subsequent stop writes it again, including after failed restoration.

## Consequences

The barrier remains the durable fact across interruption. Startup still
accounts for earlier work before reclaiming a stale barrier. In-memory attempt
counters and clocks do not survive restart. No persistence format or status key
changes. A future asynchronous driver would need explicit operation identities
and cancellation reconciliation before allowing polls to overlap.

## Replay and model boundaries

Replay a request with the initial state, authorized trigger and monotonic
opening time. For each tick supply the observed counts, drain age, root
evidence and time, then the synchronous port results in call order. The policy
plan describes a logical operation. To reproduce its individual host effects,
replay the driver against scripted ports, as in
`tests/test_recovery_feedback.py`. Compare both the ordered calls and the
resulting immutable state. A successful clear permits start. A refused start
spends one attempt. On retirement below the retry limit the driver then
rewrites the barrier. A failed rewrite spends a second attempt and replaces the
diagnostic. A successful rewrite retains the original start fault.

The RFC 0001 transaction model checks ledger ownership and phase order. Its
accounting step abstracts the service observation because the ledger cannot
represent detached service activity after its last token returns. The phase
inventory therefore cannot prove that a queued stop has completed. Check this
separate backend contract at the driver boundary with
`test_queued_stop_with_no_retained_tokens_still_needs_proof`. A live service
with zero retained tokens must stay in accounting with its barrier intact. Only
an integer zero from the stopped-and-empty probe authorizes restart. Missing,
malformed and non-zero responses incur backoff.

The direct policy boundary in `tests/test_domain_imports.py` uses the shared
package import resolver, including dotted imports, aliases and relative
imports. Its negative controls must reject manager imports even when named
alongside a permitted policy module.

The coarse state machine advances beyond backoff to exercise every phase.
Complement it with generated polling instants strictly between the last two
grace attempts in `tests/test_recovery_backoff_interruption.py`. In
`tests/test_recovery_interruptions.py`, generate histories of refused barrier
writes, invalid accounting, failed clearance and repeated supervisor startup
with an unavailable manager. Each example checks the injected calls, retry
state and durable marker before allowing a fresh supervisor with a verified
empty cache to reach the pool boundary. The test stops before opening a pool.

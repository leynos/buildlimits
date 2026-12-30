# Architectural decision record (ADR) 0020: bounded cross-process tracing

## Status

Proposed. This design for #129 extends [ADR 003][restart]. It adds no runtime
behaviour. It succeeds the tracing discussion in the upstream compile-admission
metrics decision (df12-ansible ADR 0013) only for Buildlimits. The local
[ADR 013][timing] governs cache observations and remains unchanged.

## Date

2026-12-26.

## Context and problem statement

A recovery counter tells an operator that the supervisor attempted recovery. It
cannot identify which queued requests waited for the cache barrier, or whether
a retry reached a new supervisor. Existing restart spans describe local
operations. Joining by time alone can blame an unrelated recovery on a busy
host.

## Decision drivers

- Keep compiler inputs private and the admission path independent of observers.
- Limit journal traffic even during repeated recoveries and retry storms.
- Distinguish observed causation from a missing response or a lost record.

## Requirements

### Functional requirements

Reconstruct a sampled adapter invocation, its admission attempts, the pool
reads they depended on and any recovery that actually blocked them. Show which
service actions belonged to that recovery.

### Technical requirements

Use the installed OpenTelemetry software development kit (SDK) and native
journal sink from ADR 003. The original issue assumed a standard-library-only
runtime. The project already declares the SDK. Add no dependency, collector,
network endpoint or persistent request index.

## Options considered

### Option A: forward arbitrary trace context

A common parent simplifies rendering but lets a requester inject identifiers,
baggage and sampling choices. A recovery can block several unrelated requests
and has no unique request parent.

### Option B: link locally generated spans at observed boundaries

A supervisor can return its own opaque identifier to the adapter. Each side
controls its own sampling and identifiers. Losing the response loses the link,
but cannot misattribute a request to another compile.

## Decision outcome / proposed direction

Choose option B. Keep schema 1 and its existing emission policy intact. Enable
the additional schema only during an operator-selected diagnostic window,
disabled by default.

### Span contract

Use one native journal datagram per completed span. Retain the
`BUILD_LIMITS_TRACE_` prefix and the following suffixes from
`buildlimits/tracing_export.py`. Reject unknown fields and invalid values
before export. All integers use unsigned decimal notation except identifiers.

- `SCHEMA` is `2`, `EVENT` is `span_completed` and `SOURCE` is `adapter` or
  `supervisor`.
- `ID` and `SPAN_ID` are independently generated non-zero random identifiers
  in 32 and 16 lower-case hexadecimal digits respectively. Reuse the trace ID
  within a local operation tree. Each span gets a fresh span ID.
- `OPERATION` is one of the operations below. `OUTCOME`, `FAILURE_CATEGORY`
  and `STOP_MODE` use the closed schema 1 vocabularies. Use `unknown` for
  missing evidence and `none` for an inapplicable category or mode.
- `DURATION_MS` measures local monotonic elapsed milliseconds, truncated and
  clamped to 0 through 86,400,000. `RETRY_ATTEMPT` starts at zero and saturates
  at 1,000,000.

Add optional `PARENT_SPAN_ID` within the same trace and at most one external
link per span. A link requires all three of `LINK_ID`, `LINK_SPAN_ID` (same
formats as the target) and `LINK_KIND` (`response`, `pool`, `held`, `retained`,
`observed` or `blocked`). Omit absent fields. Never include requester
identifiers, arguments, environment values, paths, command output, raw errors,
process identifiers, unit names, cache keys, arbitrary attributes or payloads.
Use a constant journal message. Ignore ambient trace context and baggage.

### Join rules

1. Start an `adapter_call` root per invocation. Give each send, including a
   retry, an `adapter_attempt` child. A `Queued` reply is an event within that
   attempt, not its end. End the attempt at `Admitted`, a terminal refusal, or
   disconnect. Start a fresh `admission` root in the supervisor for each
   received attempt, ending at refusal, admission or cancellation. Keep its
   pair of IDs with the request. Never accept trace IDs from the request.
2. Keep wire version 1. During the diagnostic window, the adapter may offer
   support with the optional top-level JSON field `"trace_schema": 2` on a
   compile request. Existing decoders ignore additional fields. Only the
   integer 2 enables a reply extension. A participating supervisor returns
   `trace_link` as one JSON string containing the 32 digits of its admission
   trace ID followed by the 16 digits of its span ID. This acknowledges the
   offer without an extra round trip. Send the same pair on each `Queued` and on
   `Admitted` or a pre-admission `Refused`. A later `Finished` closes
   execution and carries no link. Omit either optional field if encoding it
   would exceed the frame limit. Without an offer, send legacy replies. Accept
   a link only on the corresponding local connection after an offer. Ignore
   missing or malformed fields. On conflicting pairs or disconnect, leave the
   attempt unlinked. A retry starts a new attempt.
3. Start a `pool_read` root when the supervisor submits one asynchronous read
   to the pool port, and end it when the reader thread's result or failure is
   received by the supervisor. Carry the pair in the read result across that
   thread boundary with the observation. Do not start spans inside the reader
   thread. When a request is submitted while a pool read is outstanding, start
   its `admission_wait` at submission and link it to that read. This is the
   observed beginning of its wait for that token attempt. If a read is already
   complete, the wait starts when the next read is submitted for queued work.
   End the wait at selection, cancellation, refusal or disconnect. A request
   that remains queued across reads ends its current wait at each read result
   and starts another when the next read is submitted. Emit a zero-duration
   `admission_selection` child linked by `pool` when a result selects a
   request. A shared read keeps one identity for every consumer of that result.
   Keep only bounded trace-side state for requests observed at submission or
   selection. Never scan the admission queue solely to create or finish spans.
4. Start a `cache_recovery` root before the transaction's first effect,
   including the manual path's cache hold. Root lifetime follows the open
   transaction and ends only when it is retired or interrupted. A failed action
   does not end the root when recovery retries. Exhaustion is an event at the
   failure limit, not a terminal state if the stop phase continues retrying.
   Use children `service_stop`, `accounting` and `service_start` around the
   corresponding effects, ending on observed result or timeout. Dispatch alone
   leaves the outcome unknown. These spans measure the supervisor view of
   managed sccache and pool operations. Never instrument third-party internals
   or forward context into a compiler or service environment.
5. Observe the actual cache decision in `Admission.token_arrived`. When an
   otherwise cacheable launch goes direct because the open transaction owns the
   cache hold, emit an instantaneous `cache_bypass` child of the selected
   admission with a `held` link to that transaction. Use the existing decision
   result and hold owner, never a second policy call. If the owner is unknown
   or another condition already excluded caching, omit the link.
6. Retain the admission pair alongside the sampled group in a bounded observer
   table until retirement or window expiry. The drain poll runs before the
   recovery tick and alone releases drained tokens. Emit an independent
   `group_release` root with a `retained` link to the original admission. If a
   recovery is open at that poll, add a `recovery_observation` child with an
   `observed` link to it. This records the state at release without attributing
   the release to recovery. Require the same group object and confirmed removal
   in `release_drained`. Ignore stale groups. Never identify a later recipient
   by token byte. A shared pool can transfer capacity to another process. Drop
   entries beyond 64 groups and omit links for missing entries. The table must
   never keep a retired group alive.
7. A cache hold does not suspend selection. Reserve `blocked` for a transition
   that explicitly defers selection of a particular request for recovery. Start
   an `admission_wait` child linked to the responsible recovery on that
   transition and end it at unblock, cancellation, refusal or attempt change.
   The current scheduler has no such transition and emits no such link.
   Likewise, a retry without a response cannot be attributed to recovery.
   Record the adapter attempt without guessing why the peer disappeared.

For example, two attempts under one adapter root can link to separate admission
roots. If only the first waited for a pool read, its wait links to that read. A
concurrent recovery does not establish why the read took that long. Never infer
a missing edge from timestamps.

### Cost, retention and failure

Limit the diagnostic window to 60 seconds from a shared operator deadline, also
capped by a local monotonic timer. Admit at most 64 active schema 2 spans per
process and eight starts per root including the root. Drop new starts on
overflow. Keep only the current wait and cause per traced request. Discard
unfinished spans at expiry without awaiting them.

Route new spans through a supervisor-owned non-blocking local Unix datagram
socket restricted to the service owner (private runtime directory, mode 0700).
Validate peer credentials and schema, reject truncated frames and accept only
adapter operations on this socket. Cap each frame and each encoded journal
datagram at 1,024 bytes including field names and delimiters. Use a 64 KiB
receive buffer request, no application queue and at most eight receives per
event-loop turn. Apply one shared limit across local and received spans of
eight journal sends per second (monotonic fixed windows) and 256 sends per
supervisor diagnostic session. Drop excess records without retry. A restart
ends the session and requires explicit reactivation.

Retain zero completed spans in the runtime after dispatch. The service owner
reads schema 2 with `journalctl`, filtering by boot, user and diagnostic
window, taking at most the latest 256 records per session. Join on exact
identifier pairs and reject conflicting duplicates. Mark missing targets as
gaps. The host journal controls physical retention and access. Rotation can
shorten the available history. The session budget bounds additions to 256 KiB
of encoded fields before journal metadata.

End the measured region before export. Guard the entire telemetry path against
re-entry, including SDK callbacks, transport, validation, drop accounting and
journal writes. Never instrument the diagnostic socket or sink. Preserve the
SDK disable switch. On any observer failure, discard the observation. Never log
the exception or emit another span about it. Permit only saturating local drop
counts. No flush, blocking send, fallback output or cancellation of application
work is allowed. Admission, token release, recovery, retry deadlines and
compiler results never consult trace state.

### Accounting

The existing metric owners still count every qualifying transition.
`recovery_attempts` counts failed recovery actions, not transaction openings.
`recovery_failures` counts transactions retired with a fault, not each failed
action. `recovery_exhaustions` records reaching the failure limit, and
`recovery_completions` counts retired transactions, including faulted endings.
These counters are not a span count, and a clean transaction can open without
incrementing `recovery_attempts`. Keep `recovery_stale_openings` and
`recovery_roots_deadline_stops` independent as well. Traces can explain an
example. Never derive totals from spans, add identifiers to metrics or feed
traces to `build-limits-metrics`.

## Goals and non-goals

Explain observed waits, bypasses and releases without changing scheduling. A
retained grant and a pending read establish concurrent demand, but cannot
identify which requester would have received that capacity. Fleet aggregation,
durable audit history and exact reconstruction after crashes are out of scope.

## Migration plan

1. Add reader and protocol compatibility tests before enabling any producer.
   Verify old peers, malformed extensions and missing responses.
2. Exercise two queued requests during one recovery and a retry across a
   restart. Select one cacheable request during the hold and one after it. Only
   the former links to recovery by `held`. Verify `retained` links to the
   releasing group’s original admission, separate pool links, no `blocked` link
   and no inferred cause for a disconnected retry.
3. With the window enabled, saturate each bound and inject SDK, socket and
   journal failures, including recursive callbacks. Compare command results,
   token ownership and metric counts with tracing disabled. Disable the window
   to roll back without migrating data.
4. Update df12-ansible ADR 0013 to link this successor. The cross-repository
   backlink remains an integration task because this change is limited to
   Buildlimits.

### Verification of invariants

Keep the named migration scenarios as parameterized tests. Add Hypothesis
coverage for invariants over arbitrary frames, identifiers, groups, polls and
event orderings. Target `tests/test_trace_join_properties.py` for exact-pair
joins, conflicting duplicates and disconnects. Target
`tests/test_trace_window_properties.py` for the 64-group bound, stale-group
rejection and release of retired groups across generated poll sequences. Target
`tests/test_trace_budget_properties.py` for span-start, send-rate and
session-budget limits under generated event orderings.

Use the repository's existing `modelcheck` and FizzBee tooling for lifecycle
transition sequences that are clearer as a state machine, including recovery
retries and group retirement. Keep the two-request recovery and restart cases
as readable parameterized examples alongside those generated checks. Do not
introduce proof obligations unless the design adds a lemma.

## Known risks and limitations

A same-user sender can consume the diagnostic budget. Traces provide no
authority for operational decisions. Long builds can outlive the window.

## Outstanding decisions

Maintainer acceptance is pending. No runtime change is requested by #129.

## Architectural rationale

The adapter and supervisor own the message boundary. Effect drivers observe
external work. The scheduling and recovery cores need no telemetry dependency
and remain testable without a journal.

[restart]: adr-0003-bounded-restart-tracing.md
[timing]: adr-0013-cache-outcome-timing-and-correlation.md

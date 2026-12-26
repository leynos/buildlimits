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
formats as the target) and `LINK_KIND` (`response`, `pool` or `blocked`). Omit
absent fields. Never include requester identifiers, arguments, environment
values, paths, command output, raw errors, process identifiers, unit names,
cache keys, arbitrary attributes or payloads. Use a constant journal message.
Ignore ambient trace context and baggage.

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
   thread. When the result lets admission select a request, emit a zero-duration
   `admission_selection` child linked by `pool`; when it leaves a request
   waiting, emit an `admission_wait` child linked by `pool`. A request that
   remains queued across reads ends its current wait at each read result and
   starts a new wait only if the next result still leaves it waiting. A shared
   reading keeps one identity for all consumers of that result.
4. Start a `cache_recovery` root when a recovery transaction opens, before its
   first effect. End on completion, failure, exhaustion or interruption. Use
   children `service_stop`, `accounting` and `service_start` around the
   corresponding effects, ending on observed result or timeout. Dispatch alone
   leaves the outcome unknown. These spans measure the supervisor view of
   managed sccache and pool operations. Never instrument third-party internals
   or forward context into a compiler or service environment.
5. Cache recovery currently holds cache composition while admission can still
   select a request when a token arrives. Therefore an active recovery alone
   does not prove that a queued request waited for a recovery barrier. Emit a
   `blocked` link only if the recovery core supplies an explicit state
   transition proving that the barrier prevented that request's selection. This
   ADR does not define such a transition, request-level attribution, or an
   observable retained-token-to-request link. Until that evidence exists, omit
   `blocked` links and describe the relationship as unobserved. Do not infer it
   from overlapping spans or timestamps. If a future design adds the
   transition, start an `admission_wait` child at that transition and end it at
   unblock, cancellation, refusal or attempt change. Split at a change of
   cause, record only the first wait per cause and attempt, and never scan the
   queue just for tracing.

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
`recovery_failures` counts failed attempts, `recovery_exhaustions` counts
exhausted recovery, and `recovery_completions` counts completed recovery. These
counters are not a span count and a clean transaction can open without
incrementing `recovery_attempts`. Keep `recovery_stale_openings` and
`recovery_roots_deadline_stops` independent as well. Traces can explain an
example. Never derive totals from spans, add identifiers to metrics or feed
traces to `build-limits-metrics`.

## Goals and non-goals

Explain individual waits without changing scheduling. Fleet aggregation,
durable audit history and exact reconstruction after crashes are out of scope.

## Migration plan

1. Add reader and protocol compatibility tests before enabling any producer.
   Verify old peers, malformed extensions and missing responses.
2. Exercise two blocked requests sharing one recovery and a retry across a
   restart. Check the actual edges and absence of injected payloads.
3. With the window enabled, saturate each bound and inject SDK, socket and
   journal failures, including recursive callbacks. Compare command results,
   token ownership and metric counts with tracing disabled. Disable the window
   to roll back without migrating data.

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

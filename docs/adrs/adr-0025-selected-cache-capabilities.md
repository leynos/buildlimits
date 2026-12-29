# Architectural decision record (ADR) 025: select cache capabilities once

## Status

Proposed on 26 December 2026 for issue #141. This refines
[ADR 006](adr-0006-kache-cache-backend.md) without changing its accounting
rules.

## Date

2026-12-26.

## Context

The supervisor constructed a managed sccache service even for direct and kache
deployments. Admission checked whether work could outlive a scope, while
recovery and start-up independently inferred that fact from a mode string. A
disagreement could leave detached work outside token accounting.

## Decision

Select composition, optional detached control and optional containment
observation together. Reject a detached backend unless the same object supplies
control. Reject control for an in-scope backend. Admission reads the selected
scope capability. Recovery receives the presence of detached control as a fact,
and the watch uses that port for start-up and drain observations. The mode
still validates configuration and names the service in operator output.

Keep the service unit and transport exceptions inside the sccache adapter. A
refused command raises `CacheError` with the adapter diagnostic. Failure to
read detached work retains its tokens. Start-up still requires strict
accounting before opening the pool. Use `cache_backend.require_empty` at every
strict accounting boundary. Only integer zero proves that the service is
stopped and empty. A non-zero result, malformed answer or fault cannot advance
recovery or release the restart barrier.

Detached control declares the marker honoured by its restart authority. The
supervisor rejects a different marker before opening any descriptors. Every
start path, including an independent restart, must check it while starting. The
sccache deployment supplies this guarantee through its unit condition. An
alternate service must provide equivalent exclusion. Declaring a path alone
cannot verify an external watchdog, so qualify each deployment by attempting a
restart while accounting is pending.

Keep the existing `manager` status category for unreadable service state. The
control port supplies the diagnostic. Common guidance requires restored
visibility without attributing the fault to a particular transport.

Select the kache observer only for kache. It reports uncovered processes at
placement, polling and status sampling. An observer cannot return a token or
prove a scope empty. An unreadable process remains subject to the limits
recorded in ADR 006.

## Consequences

Direct execution needs neither optional port. A new in-scope backend can supply
its own process identification without changing recovery. A detached backend
can implement its own service controls without exposing a systemd unit.
Existing configurations retain their status fields and cache attribution. The
kache observer identifies its backend to preserve the legacy
`stray_kache_processes` field and warning. Other observers report uncovered
work in `stray_cache_processes` and leave the legacy list empty. The absence of
a control port prevents manual and automatic recovery from starting. A
synthetic detached backend exercises the transaction in
`tests/test_cache_capabilities.py`.

The selected observer supplies its status prefix through the cache guard.
Status rendering uses `guard.status_prefix` to select the wire fields. Read and
refresh operations receive path providers. `SupervisorPorts` groups the
optional user manager and selected cache adapters for embedded construction.
This grouping keeps independent telemetry and clock inputs explicit without
adding another constructor parameter.

The selected backend also supplies a label factory. The supervisor passes its
process identifier to `label_source` when constructing the outcome shell. The
sccache factory binds the socket directory to `RequestLabels`. Backends without
a labelling protocol use `no_labels`. Label selection neither controls detached
work nor authorizes token returns.

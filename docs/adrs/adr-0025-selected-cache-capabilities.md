# Architectural decision record (ADR) 025: select cache capabilities once

## Status

Proposed on 26 December 2026 for issue #141. This refines
[ADR 006](adr-0006-kache-cache-backend.md) without changing its accounting
rules.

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
accounting before opening the pool.

Select the kache observer only for kache. It reports uncovered processes at
placement, polling and status sampling. An observer cannot return a token or
prove a scope empty. An unreadable process remains subject to the limits
recorded in ADR 006.

## Consequences

Direct execution needs neither optional port. A new in-scope backend can supply
its own process identification without changing recovery. A detached backend
can implement its own service controls without exposing a systemd unit.
Configuration, status fields and cache attribution remain unchanged. The
absence of a control port prevents manual and automatic recovery from starting.
A synthetic detached backend exercises the transaction in
`tests/test_cache_capabilities.py`.

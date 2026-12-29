# Architectural decision record (ADR) 021: local and shared capacity

## Status

Proposed for issue #136 on 2026-12-26.

## Context

A single supervisor can enforce a finite budget without a privileged device.
Replacing a shared device silently would multiply capacity by the number of
supervisors. Restarting a local ledger too early could admit work alongside
survivors of a failed supervisor.

## Decision

Use the application-owned `pool_port.PoolPort` only for admission capacity.
After acquiring the singleton lock and completing scope, managed cache and
recovery accounting, open either `local_pool.LocalPool` or `pool.TokenPool`.
Both serve one outstanding request through a selector descriptor. Admission
owns queueing and priority. The shell observes composition permission at
delivery. An unavailable observation marks admission unhealthy so the grant
returns through the ordinary late-grant transition. Gauge sampling, including
clock reads for effect timing and shutdown, must never prevent an ownership
effect from running. A failed sample loses telemetry alone.

Grant identities are opaque bytes. Only Guildmaster interprets a device byte.
Local grants have fresh identities so returning a stale grant cannot restore
another group's slot. Each delivery combines a generation with an opaque
identity. A duplicate active identity fails delivery. The ledger grows with
held work. A pending request reserves no capacity until delivery. Closing a
supervisor leaves replacement admission behind the same accounting barrier in
either mode.

Use local admission without a configuration file. Preserve Guildmaster for
legacy files, including empty ones, and require explicit selection in new
provisioning. Guildmaster failures remain terminal. The
[operator guide](../users-guide.md#choosing-a-token-pool) describes upgrade and
rollback, including the risk to existing fileless deployments.

The `cache_permitted` observation preserves invariant Q2 in
[RFC 0002](../rfcs/rfc-0002-cache-hit-prediction.md). The design of 3B can use
the observation to decide whether a promotion is eligible. Under
[ADR 017](adr-0017-priority-admission-for-gating-compiles.md), priority
determines which request receives the token. Neither ranking nor prediction can
grant cache permission.

## Consequences

Two local supervisors enforce separate limits. Only Guildmaster can coordinate
independent supervisors. Its reported capacity remains an operator estimate.
Before rollout, qualify handle reclamation and concurrent independent readers
on a dedicated device. A first-in, first-out pipe reproduces blocking reads but
cannot establish reclamation on process death.

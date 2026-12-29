# Architectural decision record (ADR) 029: typed status snapshot boundary

## Status

Accepted for issue #149 in pull request #180.

## Context

Status combines supervisor-owned ledger values, cache observations, recovery
state and optional diagnostics. The sampler must take one monotonic reading,
while presentation needs a stable JSON shape with bounded rounding and unknown
values preserved. Placing JSON key names and rounding on recovery-domain values
made domain code responsible for a presentation format.

## Decision

Keep `status.sample` as the adapter that collects a `status_snapshot.Snapshot`
from one supervisor turn. Keep the snapshot and
`recovery_outlook.RecoverySnapshot` typed and free of host handles. Put status
keys, optional-section rules and presentation rounding in
`status_snapshot.project` and its recovery mapping. `recovery_command.describe`
uses the same recovery mapping so the operator reply and status document retain
identical recovery fields.

Convert retained compiler labels and directories to `str | None` at the
sampling boundary. Unknown or invalid metadata stays `None` rather than
entering the typed read model as an arbitrary object.

## Consequences

The projection remains host-free and produces a fresh JSON-compatible document.
Recovery policy can change without owning status key names. Status and recovery
consumers continue to receive the same fields and rounding. Changes to the
public status document still require focused projection and snapshot tests.

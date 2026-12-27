# Migrating to 0.3.0

This guide covers the opt-in resource lease handoff added in version 0.3.0.
Existing legacy `RUST_CLEANUP_LEASE_FDS` launches keep their current behaviour;
strict handoff is an experimental path that operators enable explicitly.

## Before enabling strict handoff

Strict handoff requires matching producer, cleaner, supervisor and adapter
revisions. Upgrade Buildlimits and rust-cleanup together, then verify the
selected revisions before enabling the producer option. An older adapter can
forward unknown inheritable descriptors, so do not enable strict offers until
the adapter and supervisor both support RFC 0004.

Use the direct `rust-cleanup-lease --lease-handoff v1 -- build-limits-rustc`
entry point for one contained compiler invocation, followed by the compiler and
its arguments. Do not wrap Cargo itself. Strict requests bypass shared caches,
including detached cache services, and fail closed if custody is refused or its
acknowledgement is lost. The guarantee applies to contained, uncached writers;
a slot count does not prove that a lease can be released.

The operator-facing sequence and limitations are in the
[users' guide](users-guide.md#experimental-resource-lease-handoff). The wire
and custody contract is in [RFC 0004](rfcs/rfc-0004-resource-lease-handoff.md).

## Rollback

Disable new strict launches first. Drain all producer fences before rolling
back either project; never remove a fence based only on admission or cache-slot
counts. Keep legacy lease launches on their existing path during migration.

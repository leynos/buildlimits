# Architectural decision record (ADR) 019: lease descriptors close on exec

## Status

Proposed. The decision is implemented on the lease-descriptor branch; accept
this record when that work merges.

## Date

2026-12-16.

## Context and problem statement

rust-cleanup's `rust-cleanup-lease` launcher takes a shared `flock` per build
tree and passes the lock-file descriptors into Cargo. The descriptors are
inheritable, so the lease outlives a killed launcher for as long as any child
holds one, and their numbers are published in `RUST_CLEANUP_LEASE_FDS` as
comma-separated decimal integers.

The compiler adapters run inside that tree. An `sccache` client that finds no
server starts one, and the new daemon inherits every inheritable descriptor its
parent holds. The daemon outlives the build, so it would hold the lock
indefinitely and rust-cleanup would never reclaim the tree.

## Decision drivers

- A daemon started under an adapter must not be able to pin a lease.
- The lease must still hold for as long as the build runs.
- A malformed or stale value in the environment must never fail a compile.
- A descriptor the variable does not name must never change.

## Options considered

### Option A: close the descriptors in the adapter

Closing the adapter's copies would release nothing, because Cargo and the
launcher hold their own, but it would also break a nested rust-cleanup launcher
that expects to inherit them, and a later `close` of a reused number would
close an unrelated descriptor. Rejected.

### Option B: mark the descriptors close-on-exec

Setting `FD_CLOEXEC` on the adapter's copies keeps every descriptor open in the
adapter and closes it at each `exec`. Nothing the adapter starts inherits it,
and the supervisor's descriptor set for an admitted compiler omits it. Chosen.

### Option C: leave the descriptors alone and fix the daemon

The adapters cannot control how an `sccache` client or another tool starts a
daemon. Rejected.

## Decision outcome

`buildlimits.lease_fds.close_on_exec` reads `RUST_CLEANUP_LEASE_FDS` and sets
`FD_CLOEXEC` on each descriptor of 3 or above that it names.
`adapter.rustc_main` and `adapter.rustdoc_main` call it before rustdoc
resolution, the toolchain environment or any spawn.

- It only adds a flag. It never closes a descriptor.
- An entry that is not a decimal number from 3 to `2**31 - 1` is reported on
  stderr and skipped; the compile goes on. Length is checked before conversion
  so that a digit string past Python's integer-conversion limit is a malformed
  entry, not an exception.
- A number that is not open is stale and is skipped silently.
- After marking the descriptors, `lease_fds.release` removes the variable from
  the adapter's own environment. Every descendant has the descriptors closed on
  exec, so the numbers are stale there. If a descendant reused one for another
  descriptor (a jobserver, say), a nested adapter would otherwise mark that
  descriptor close-on-exec and the nested compiler would lose it.

### Effect on rust-cleanup's nested launcher

rust-cleanup's `lease_handoff.inherited_lease_descriptors` is the only other
reader of the variable. It runs `fstat` on each number and accepts it only when
the device and inode match a registry lock file, so it never trusted the
numbers blindly. Below an adapter the descriptors are already closed on exec,
so every `fstat` fails and the launcher inherits nothing from the variable with
or without this change. Removing the variable therefore loses no descriptor
that the launcher could have used, and it takes away the stale numbers that
this adapter, which has no registry to check against, could not validate.

## Consequences

- A lease holds until Cargo and the launcher exit, and no daemon started under
  an adapter can extend it.
- The variable is absent below the adapters. Tooling that wants the lease
  descriptors must read them from Cargo's environment, above the adapter.
- A nested build under an adapter takes its own leases through its own
  launcher; it does not share the outer ones.

## Addendum on strict lease custody

The maintainer jointly ratified
[RFC 0004](../rfcs/rfc-0004-resource-lease-handoff.md) for
[Buildlimits #138](https://github.com/leynos/buildlimits/issues/138) and
[rust-cleanup #70](https://github.com/leynos/rust-cleanup/issues/70), subject
to review and integration checks. This decision covers the opt-in v1 handoff.
It leaves the legacy close-on-exec rule in force. It does not authorize
deployment.

Strict mode requires a verified adapter, a matching supervisor and upgraded
cleaners. The producer's custodian must protect the scope before the held child
can start. The adapter marks the offered descriptors close-on-exec and keeps
their numbers out of the compiler environment. Cacheable strict frames are
refused because independently dispatched work can outlive the scope.

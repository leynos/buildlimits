# RFC 0004: Resource lease handoff

## Preamble

- **RFC number:** 0004
- **Status:** Jointly ratified subject to review and integration checks.
- **Created:** 2026-12-26
- **Scope:**
  [Buildlimits #138](https://github.com/leynos/buildlimits/issues/138) and
  [rust-cleanup #70](https://github.com/leynos/rust-cleanup/issues/70).

## Summary

A compiler may still write after its launcher, adapter and supervisor have
exited. A cleaner must still find a shared lock on every protected tree at that
point. This proposal passes copies of existing locks to an independent
custodian before releasing a compiler. Both projects must agree the protocol
before activation.
[ADR 019](../adrs/adr-0019-lease-descriptors-close-on-exec.md) continues to
govern deployed adapters.

## Problem and evidence

Consider two builds with detached cache work. One compiler stops. The aggregate
count permits returning a token under
[ADR 012](../adrs/adr-0012-attributed-server-drain-release.md), but either
build could still be writing. Both sets of leases must survive. Sending the
locks to the daemon would instead pin finished builds for the daemon's entire
lifetime.

Run `uv run pytest -q tests/test_lease_custody.py` on Linux. The experiment
uses the existing descriptor transport and a separate exclusive lock probe.
After the launcher closes its copy, a queued copy still blocks cleanup. Closing
the supervisor copy then permits cleanup immediately in the control. With a
second transfer the probe remains blocked until the custodian closes its copy.
This isolates kernel reference lifetime. It simulates process loss by closing
the corresponding descriptors and does not establish process isolation, writer
completion or a production incident.

## Proposed design

### Producer and adapter

The proposed environment entry `BUILD_RESOURCE_LEASE_FDS=v1:7,9` names two
already locked, inheritable regular files in the receiving process. The
producer validates each against its own registry, including device, inode,
marker exclusions and shared lock ownership. No participant opens a supplied
path, acquires a replacement lock or explicitly unlocks a shared description.
An explicit unlock would affect every copy.

Accept one to sixteen distinct canonical ASCII decimal integers from 3 to
2147483647, without spaces, signs or leading zeroes. Reject the entire offer on
unknown versions, duplicate files, closed descriptors, collisions with standard
streams or jobserver handles, or simultaneous legacy and neutral variables.
Validate the whole set before changing flags. The producer must ensure the
numbers still identify its files. The adapter cannot authenticate an arbitrary
reused regular file from a number alone. This limits the stale-reference
criterion of issue #138. If the producer supplies a recycled number naming an
unrelated regular file, the adapter may mark that file close-on-exec. Only
unoffered descriptors have an unconditional flag-preservation guarantee. Never
activate strict mode with an unverified producer.

Before any spawn, mark the validated set close-on-exec and remove the variable.
Keep the copies open through the final reply. A nested launch must establish
its own protection or stay within the protected scope. Reject nested strict
offers inside an admitted scope. Queue strict queries so they receive the same
protection as compilation.

### Request and acknowledgement

A matched launcher forks an independent custodian holding the original locks
before executing the adapter. The launcher passes the adapter a connected Unix
`SOCK_SEQPACKET` endpoint as `BUILD_RESOURCE_LEASE_CONTROL=v1:10` in addition
to the lock list. This protocol supports a single direct adapter invocation.
The adapter marks the endpoint close-on-exec too.

A distinct `compile-lease-v1` frame type forces older supervisors to refuse the
request. Append exactly one control right after ordinary `fd_targets` rights in
the same `SCM_RIGHTS` message. Charge the total against the 253-right transport
limit and the remaining request budget. Receive atomically with
`MSG_CMSG_CLOEXEC`. Never relocate the tail into compiler targets. Close all
received rights on truncation, mismatch, refusal or queue cancellation. Strict
invocations make one attempt and never replay on lost acknowledgement. The
actual locks stay with the adapter and producer custodian, including during
queueing. Only the producer can validate them against its registry.

The supervisor places the blocked launch child in a fresh scope and sends `arm`
with one read-only descriptor for that scope's `cgroup.events` file. The
custodian must verify the populated scope and persist a cleanup interlock for
each lock before replying `armed`. Only this exact acknowledgement permits
release. The supervisor bounds each socket operation at five seconds. A refusal
or timeout abandons the held child. Before arming, control-channel closure ends
custody without any work. A lost acknowledgement after arming still requires
the custodian to verify drain.

### Completion and faults

The custodian watches the original events file for `populated 0` or removal of
the original scope. Require containment without migration or additional
entrants. Retire the producer's fences and close retained copies once empty. On
unreadable or ambiguous state, retain the cleanup interlock. Supervisor restart
needs no custody reattachment. Death of the adapter, supervisor or both cannot
substitute for the scope observation.

The matched rust-cleanup draft fences each locked inode with a persistent
registry link before acknowledgement. Its cleaner must refuse reclamation while
that link exists, even after custodian loss. Manual recovery requires verified
completion. Never roll back the cleaner with outstanding fences. Buildlimits
needs no registry access.

Strict launches bypass all configured caches and use direct compilation. Reject
any strict frame requesting caching. The guarantee excludes wrappers that
independently submit work to shared services. Supporting detached execution
requires a barrier against new submissions followed by verified stop and empty
control group, or trustworthy per-request writer completion. Neither a token
return nor a quiet reading suffices. Pool backend selection remains independent.

Offer diagnostics distinguish invalid input from an unavailable or refusing
custodian without printing raw descriptor numbers. Retained-resource counts and
cleanup diagnostics belong at the producer registry. Admission status alone
cannot report their lifetime.

## Migration and acceptance

Keep legacy-only launches on ADR 019. Install a matching supervisor and
adapters before enabling the producer option. Require positive operator
verification of adapter support. An old adapter could forward unknown
inheritable descriptors. Disable new strict launches and drain all custody
before rollback.

The private user-manager test in `tests/test_lease_custody_systemd.py` accepts
an explicitly selected companion launcher and uses real lock probes. The
matched run used
[Buildlimits `145f941`](https://github.com/leynos/buildlimits/tree/145f941be0c89fffb2dcac0cc5f8dfc094d33ff2)
and
[rust-cleanup `b389ea26`](https://github.com/leynos/rust-cleanup/tree/b389ea264db80021efd4d2b40fb20cc83bb1b2ac).
It checked ordinary completion, adapter death, supervisor death and a
shared-cache cancellation alongside a strictly contained writer. The last case
checks that a detached token returns while the strict writer remains protected.
The matched cleaner trials also checked nested outputs, queued protection,
restart refusal and fresh invocation. After custodian and supervisor loss, the
kernel locks were gone while the writer survived. The persistent fence
prevented reclamation until verified manual recovery.

The current systemd fixture selects its launcher through
`BUILD_LIMITS_LEASE_LAUNCHER` and verifies a clean, editable rust-cleanup
checkout at revision
[`b39b20df`](https://github.com/leynos/rust-cleanup/tree/b39b20dfc8c4e4aec870935330fce354683ffb29).
Repeat the trials whenever either pin changes.

Rust-cleanup reports unresolved post-arm custody as `lease-custody-pending` and
keeps its persistent fence. Buildlimits placement spans report refusal, timeout
and unavailable-custodian outcomes before release; they do not detect a
custodian lost after `armed`. Manual fence recovery is allowed only after
independent verification that the original scope reports `populated 0` or has
been removed. Token return and supervisor restart are not drain evidence.

The admission model does not cover custody or fence durability.
`tests/test_lease_custody_state_machine.py` drives the adapter, placement,
custody handshake, release barrier and drain through generated event sequences.
It checks the cleanup interlock against a producer test double. The paired
cleaner trials exercise the real custodian and persistent fence. The request
cycle in `tests/test_request_cycles.py` checks custody refusal and
barrier-release failure while the error journal is unavailable; each failed
launch returns its token, releases descriptors and leaves later admission
possible. Generated descriptor-role checks in `tests/test_lease_custody.py`
cover distinct and aliased lock lists; the offer grammar tests separately cover
order, the sixteen-lock limit and canonical decimal spelling. Review these
model, boundary and real-systemd results together before release.

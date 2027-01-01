# Migration guide: v0.2.0 to v0.3.0

This guide covers the local token-pool changes planned for v0.3.0 in the
roadmap and the opt-in resource lease handoff added in the same version.
[ADR 021](adrs/adr-0021-token-pools.md) records the token-pool decision, and
[RFC 0004](rfcs/rfc-0004-resource-lease-handoff.md) records the lease handoff
contract.

## Who should read this

Operators of a buildlimits supervisor. A supervisor started without a
configuration file now enforces a local budget of its own instead of taking
tokens from Guildmaster. A configuration file without `pool_backend` continues
to select Guildmaster.

Operators who intend to enable strict lease handoff should also read section 5.
Existing legacy `RUST_CLEANUP_LEASE_FDS` launches keep their current behaviour;
strict handoff is an experimental path that operators enable explicitly.

## Impact at a glance

| Priority          | Area               | What to do                                                      |
| ----------------- | ------------------ | --------------------------------------------------------------- |
| Required          | Fileless start-up  | Create a configuration file first if supervisors share a budget |
| Recommended       | Configuration file | Set `pool_backend = "guildmaster"` to record the shared device  |
| Optional          | Local budget       | Set `pool_backend = "local"` and remove `device`                |
| Review if enabled | Status readers     | Allow a null `device` and the additive pool fields              |
| Optional          | Lease handoff      | Upgrade all four participants before enabling strict offers     |

_Table 1: Obligations when moving from v0.2.0 to v0.3.0._

## 1. Record the pool choice for every supervisor

Separate supervisors using the local pool each have their own budget, so
deployments that require a shared host budget should keep Guildmaster. Check
the deployed configuration on every supervisor, including downstream
provisioning. Where a supervisor has no file and relies on the shared device,
create an empty file at its configuration path before upgrading.

## 2. Drain, upgrade and restart

Drain all participating builds and detached cache work, then stop all affected
supervisors. Install the new version.

## 3. Set the backend

Old versions reject the new key, so add it only after installing.

### Before

```toml
slots = 2
```

### After, sharing the Guildmaster device

```toml
slots = 2
pool_backend = "guildmaster"
```

### After, choosing a local budget

```toml
slots = 2
pool_backend = "local"
```

A local configuration containing a `device` is rejected. Restart each
supervisor and check `build-limits-status --json` before resuming work. To roll
back, restore the shared device, the old configuration and the old package
together.

Code that builds `SupervisorConfig` directly gets the local default, even when
it passes `device`. Pass `pool_backend="guildmaster"` to share a device.

## 4. Expect fewer success records

The supervisor now summarizes successful scope placements and store writes; see
[Summarized success records](users-guide.md#summarized-success-records).
Update `build-limits-metrics` together with the supervisor: an older report
undercounts store operations without saying so. Anything that counts
`scope_placement` spans must set `journal_success_records = "each"` or read the
`gauges` record. The same applies to anything that counts `shim_rank_fallback`
or `rank_report_failure` records, which were added for ranking cache misses.

## 5. Enable strict lease handoff, if wanted

Strict handoff requires matching producer, cleaner, supervisor and adapter
revisions. Upgrade buildlimits and rust-cleanup together, then verify the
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
[users' guide](users-guide.md#experimental-resource-lease-handoff).

To roll back, disable new strict launches first. Drain all producer fences
before rolling back either project; never remove a fence based only on
admission or cache-slot counts. Keep legacy lease launches on their existing
path during migration.

## What does not need to change

Queue order, gating-first admission and the token accounting for cached work
are unchanged. An explicit or legacy Guildmaster configuration keeps one shared
budget, and never falls back to a local budget when the device is unavailable.
The status document gains `pool_backend`, `pool_scope` and `capacity_source`,
and the text summary reports them. Existing readers may ignore these fields.

## Migration checklist

- [ ] Every supervisor without a file has been given one, or may use a local
      budget.
- [ ] Builds and detached cache work are drained and supervisors stopped.
- [ ] The new version is installed and `pool_backend` set.
- [ ] `build-limits-status --json` reports the intended `pool_backend` and
      `pool_scope`.

## Common errors and fixes

No file was found. Create one if the supervisor should share the device:

```plaintext
no pool configuration: local capacity is per supervisor; set pool_backend to guildmaster for a shared budget
```

A local configuration names a device. Remove `device`, or select Guildmaster:

```plaintext
device requires pool_backend guildmaster
```

An old version is reading the new file. Install the new version, or remove the
key:

```plaintext
unknown setting 'pool_backend'
```

The Guildmaster device is missing. Restore the service, or choose a local
budget deliberately:

```plaintext
start-up failed: [Errno 2] No such file or directory: '/dev/guild'
```

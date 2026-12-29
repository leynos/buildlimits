# Migrating to 0.3.0

This guide covers the local token-pool changes planned for v0.3.0 in the
roadmap, upgrading the admission configuration used by 0.2.0.

## Local and shared token budgets

Fileless supervisor start-up now selects a local pool. Its configured slots are
shared by compiler groups admitted through that supervisor. Separate
supervisors each have their own budget, so deployments that require a shared
host budget should keep Guildmaster.

Existing configuration files without `pool_backend` continue to select
Guildmaster. Set `pool_backend = "guildmaster"` explicitly when retaining a
shared device. Set `pool_backend = "local"` to move deliberately to an isolated
budget, removing `device` at the same time. A local configuration containing a
`device` is rejected. Before switching, drain active compiler groups and
account for cache-server work, then restart the supervisor. Coordinate the same
choice in downstream provisioning so it preserves the intended budget.

The status document adds `pool_backend`, `pool_scope` and `capacity_source`.
The text summary reports those fields so operators can distinguish shared and
isolated capacity. Existing readers may ignore these additive fields.

# Migrating to 0.3.0

Version 0.3.0 adds local token budgets and standalone installation.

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

## Install the standalone service

The `devhost.buildlimits` collection can install the package and create its
user units. In 0.3.0, an operator can install the wheel independently and use
`build-limits-setup` to preview or write standalone user units and
configuration. This path does not install Guildmaster or a cache daemon. The
default pool is local, with direct compiler execution.

The supervisor unit requests `LimitNOFILE=65536:infinity`. Before switching,
check that the user manager's hard descriptor limit permits at least 65,536 and
covers the largest caller soft limit. See the
[quick start](users-guide.md#quick-start) for the limit checks.

Install the distribution with `uv` and preview the files for a two-slot local
pool:

<!-- tested-example: buildlimits-standalone-preview -->
```bash
uv tool install --python 3.14 git+https://github.com/leynos/buildlimits
build-limits-setup --render --slots 2
```

Review every preview section, including the absolute paths and ownership. If
the preview matches the account's systemd user manager, apply it:

<!-- tested-example: buildlimits-standalone-apply -->
```bash
build-limits-setup --apply --slots 2
systemctl --user daemon-reload
systemctl --user cat buildlimits-supervisor.service
systemctl --user enable --now buildlimits-supervisor.service
build-limits-status --ready
```

Do not change Cargo's `rustc-wrapper` or `rustdoc` settings until status
reports ready. Then point the settings at the installed `build-limits-rustc` and
`build-limits-rustdoc` commands, and restart the Cargo processes that inherit
those settings. The complete setup procedure, including flag choices and the
readiness checks, is in the user's guide under
[Installation](users-guide.md#installation).

For a host previously managed by dev-env-rocky, do not apply the standalone
files over the collection's files. Coordinate the ownership change with the
host operator, inspect the current supervisor and pool state, and follow
[Migrating from the dev-env-rocky copy](migrating-from-dev-env-rocky.md) for
the collection handover and safe restart procedure. Keep the prior collection
available until the standalone service has passed its readiness checks and a
compiler invocation has completed through the new wrapper.

To roll back the standalone setup, restore Cargo's previous wrapper settings
and restart the affected Cargo processes. Stop and disable the standalone
supervisor only after those processes no longer use it. Remove only files
created by `build-limits-setup` after checking their contents and ownership.
Reinstalling or changing the Python tool does not remove the generated user
units or configuration.

## Archive configuration

Archive `run` and `retain` refuse an explicitly selected `--config` file that
is missing or unreadable. The read-only `inspect` command accepts a missing
file but rejects an unreadable or malformed file.

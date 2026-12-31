# Migrating to 0.4.0

This note covers the compiler-group lifecycle change planned for 0.4.0 in
[issue #144](https://github.com/leynos/buildlimits/issues/144).

## Operator actions

1. Update parsers and alerts for compiler-scope probe failures. An unreadable
   or malformed `cgroup.events` file, including one without exactly one
   `populated 0` or `populated 1` line, no longer releases the compiler group's
   token. The reading fails the control cycle. The journal records
   `empty_check` and `control_loop` drain progress plus `internal_error`.
   Admission becomes unhealthy and the supervisor drains while retaining the
   token. Accept the repeated warning and error lines a persistent probe fault
   produces. These compiler-scope failures are separate from server
   `drain_fault` status. See [Status](users-guide.md#status).

## What does not need to change

No configuration key or metric field changes. Verified removal of the original
scope still counts as empty. Only verified emptiness allows admission to
account for the compiler group. Detached cache work can retain its token
afterwards.

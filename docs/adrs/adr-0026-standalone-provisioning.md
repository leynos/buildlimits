# Architectural decision record (ADR) 026: standalone provisioning

## Status

Proposed, 2026-12-26. Acceptance requires clean-host qualification with #136.

## Context and decision

Losing a compiler placement helper during shutdown can lose a build. Starting a
managed cache across a recovery barrier can invalidate the supervisor's
accounting. These are product guarantees. A host role alone cannot enforce them
for an independently installed wheel.

Ship the templates under `buildlimits/units`. A separate setup command renders
absolute executable paths from the installation record and defaults to the
local pool with direct execution. Explicit setup publishes complete files using
same-directory staging and exclusive hard links. Each file is individually
atomic. A crash can leave a subset, so activation is always a separate operator
step after a successful run. Retrying completes that subset. A differing
destination requires manual migration. Setup never guesses ownership from a
file name or modifies Cargo.

The setup command renders domain-owned retention defaults. Explicit `--history`
selects the standalone 1 GiB logical budget and the shared 30-day age limit from
`outcome_retention`. Existing configurations keep their legacy byte budget
unless the operator chooses another policy.

## Consequences

The user manager must support the directives in the packaged units, and the
configuration filesystem must support hard links. An upgrade requires keeping
the old installation available until active groups drain. There is no automatic
replacement, restart, or removal.

The `df12.buildlimits.admission` role in df12-ansible should consume these
assets at the package revision it deploys and retain ownership of host
prerequisites and explicit overrides. The dev-env-rocky playbook should
validate that revision and hand over Cargo only after readiness. Until that
migration lands, compare generated units with the role during upgrades and keep
a single owner on each host.

# Migrating to selected cache capabilities

This change targets the v0.3.x line after v0.3.0. The release version has not
been assigned. Operators upgrading to a release containing issue #141 should
qualify detached-cache restart exclusion before enabling admission.

The supervisor selects cache composition, detached accounting and containment
observation together. Direct and kache configurations do not create a managed
sccache controller. Detached control must declare the same restart marker as
the supervisor. A mismatch refuses startup before admission opens.

A declared marker does not establish that the loaded unit obeys it. Inspect its
condition and every external watchdog, then attempt an independent restart
while accounting is pending. The service must stay stopped until accounting
proves an exact integer zero. Boolean or floating-point zero, unreadable state
and positive counts cannot retire the barrier or authorize restart. Retain the
barrier and investigate service visibility when that proof is unavailable.

Kache retains its existing process and observation fields. Another selected
observer uses the neutral `stray_cache_*` fields and leaves the legacy kache
process list empty. An unavailable observation cannot establish an empty
process population. See
[containment guidance](users-guide.md#what-recovery-means-in-each-mode) and
[ADR 025](adrs/adr-0025-selected-cache-capabilities.md) for deployment
qualification and capability ownership.

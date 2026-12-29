# Documentation contents

- [Documentation contents](contents.md) is this index of the buildlimits
  documentation set.

## Guides

- [Release procedure](releasing.md) covers publisher setup and safe retries.

- [User's guide](users-guide.md) explains how to install, configure and
  operate compile admission: status, cache recovery, outcome recording, metrics
  and capacity changes.
- [Developer's guide](developers-guide.md) is the maintainer's manual: quality
  gates, the supervisor's internal interfaces, the test helpers and the
  repository's static-analysis exceptions.
- [Repository layout](repository-layout.md) maps every major path to its
  responsibility and conventions.
- [Migrating from the dev-env-rocky copy](migrating-from-dev-env-rocky.md)
  lists what operators must change when moving from `build_limits` in
  dev-env-rocky to this repository's 0.1.0 release.
- [Migrating to cache-outcome recording](migrating-to-cache-outcome-recording.md)
  gives the opt-in, rollback and downgrade sequence for the outcome store and
  its journal vocabulary.
- [Migrating to periodic gauge snapshots](migrating-to-gauge-snapshots.md)
  gives the reader-before-writer upgrade order, the mixed-window reading rules
  and the rollback sequence for the new `gauges` event.
- [Migrating to 0.3.0](migrating-to-0.3.0.md) covers local and shared budgets,
  standalone installation and rollback.
- [Migrating to 0.2.0](migrating-to-0.2.0.md) signposts the FizzBee model
  check, its prerequisites, the `make fizzbee`, `make model-fidelity` and
  `make model-check` targets, the `python -m modelcheck` command, the optional
  outcome archiver and segmented store, per-request cache-outcome labels (store
  format version 6, the `labelled` and `label_rate` fields and the shim and
  marker files), and what a rollback removes.

## Decisions

- [ADR 001: graceful supervisor restart](adrs/adr-0001-graceful-supervisor-restart.md)
  records why a plain `systemctl --user restart` drains running work, how the
  adapters and start-up cooperate, and the options it rejected.
- [ADR 002: keep a real toolchain compiler's library directory on the loader path](adrs/adr-0002-toolchain-library-path.md)
  records why the adapters prefix a real `rustc` or `rustdoc`'s own `lib`
  directory to `LD_LIBRARY_PATH`, how it mirrors rustup, and what stays outside
  the mitigation.
- [ADR 003: bounded restart tracing](adrs/adr-0003-bounded-restart-tracing.md)
  records the local OpenTelemetry spans, bounded journal schema and failure
  isolation used at process boundaries.
- [ADR 004: expose admission readiness in
  status](adrs/adr-0004-admission-readiness-status.md) records how readiness
  differs from supervisor health and cache reachability, while preserving
  health-only status checks and token accounting.
- [ADR 005: cache-outcome recording](adrs/adr-0005-cache-outcome-recording.md)
  records the fixed thresholds, local outcome store and observation-only design
  approved for RFC 0002 W1.
- [ADR 006: kache as an in-scope cache backend](adrs/adr-0006-kache-cache-backend.md)
  records the in-scope and detached capability split, the supported kache
  versions, the external-daemon and disabled-scheduler policies, and the
  on-host process-placement evidence behind them.
- [ADR 007: cache-outcome observation port](adrs/adr-0007-cache-outcome-observation-port.md)
  proposes the shared evidence boundary and staged sccache and kache adapters.
  It follows [ADR 006](adrs/adr-0006-kache-cache-backend.md), which records the
  kache execution backend it observes.
- [ADR 008: model-check tooling outside the wheel](adrs/adr-0008-model-check-outside-the-wheel.md)
  records why the FizzBee tooling is a top-level hexagonal package excluded
  from the wheel, and the boundaries it maintains.
- [ADR 009: periodic supervisor gauge snapshots](adrs/adr-0009-supervisor-gauge-snapshots.md)
  records why supervisor-wide counters moved to a periodic `gauges` event, how
  the time-weighted queue mean and interval peaks work, and the
  reader-before-writer upgrade order.
- [ADR 010: archived cache-outcome history](adrs/adr-0010-archived-cache-outcome-history.md)
  records why closed history is sealed and verified, how logical-byte retention
  and the timer-facing command work, and the schema and salt guarantees.
- [ADR 011: cache-outcome admission time and label-loss accounting](adrs/adr-0011-cache-outcome-admission-time-and-label-loss-accounting.md)
  records the version 3 store fields, the bounded observer/store/snapshot
  diagnostics, and the quiet-point and overflow repairs behind issue #68.
- [ADR 012: attributed server-drain release](adrs/adr-0012-attributed-server-drain-release.md)
  records why a live managed cache releases a retained token by attribution,
  how the rule relates to the stopped-and-empty proof, and why cancel-at-source
  was rejected for issue #84.
- [ADR 013: cache-outcome timing and correlation](adrs/adr-0013-cache-outcome-timing-and-correlation.md)
  records the version 5 timing and correlation fields, the decision and
  availability boundaries, the attempt correlation identity, and the replay and
  reporting contract behind issue #69.
- [ADR 014: per-request cache-outcome labels](adrs/adr-0014-per-request-cache-outcome-labels.md)
  records the sccache 0.14 verification spike, the per-compiler shell shim and
  marker file that label each request without a quiet point, the closed
  classification table, the version 6 store and the counter-window fallback
  behind issue #107.
- [ADR 015: fault priorities in the journal](adrs/adr-0015-fault-priorities-in-the-journal.md)
  records why each fault, recovery and archive state is written at a syslog
  priority through the records that already exist, and the states left at info,
  for issue #110.
- [ADR 016: OOM rank for admitted compiles](adrs/adr-0016-oom-rank-for-admitted-compiles.md)
  records why the supervisor raises each launch child's `oom_score_adj`, the
  `compiler_oom_score_adj` setting, the once-only failure line, and the
  cache-miss compile that needs the compiler shim.
- [ADR 017: priority admission for gating compiles](adrs/adr-0017-priority-admission-for-gating-compiles.md)
  records why proc-macro and build-script compiles are admitted ahead of older
  ordinary compiles by bounded bypass, how they are classified, and why the
  behaviour ships behind a default-off switch for issue #109.
- [ADR 026: standalone provisioning](adrs/adr-0026-standalone-provisioning.md)
  records unit ownership and downstream migration.
- [ADR 027: verified release publication](adrs/adr-0027-verified-release-publication.md)
  records trusted publishing, draft-first ordering, and immutable provenance.
- [ADR 019: lease descriptors close on exec](adrs/adr-0019-lease-descriptors-close-on-exec.md)
  records why the adapters mark rust-cleanup lease descriptors close-on-exec,
  why they keep their own copies, and why they then remove
  `RUST_CLEANUP_LEASE_FDS`.
- [ADR 021](adrs/adr-0021-token-pools.md) records token ownership, pool scope
  and compatibility for existing Guildmaster installations.

## Conventions

- [Documentation style guide](documentation-style-guide.md) defines the
  spelling, structure, Markdown, Architecture Decision Record (ADR), Request
  for Comments (RFC), and roadmap conventions used by this documentation set.
- [Scripting standards](scripting-standards.md) explains the preferred Python
  scripting stack, command execution patterns, and test expectations for helper
  scripts.

## Engineering practice

- [Complexity antipatterns and refactoring strategies](complexity-antipatterns-and-refactoring-strategies.md)
  explains cognitive complexity, the bumpy-road antipattern, and refactoring
  approaches for maintainable code.
- [Local validation of GitHub Actions with act and pytest](local-validation-of-github-actions-with-act-and-pytest.md)
  explains how to validate workflow behaviour locally before relying on remote
  Continuous Integration (CI) runs.

## Planning

- [Priority admission ExecPlan](execplans/issue-109-priority-admission.md)
  records the default-off admission policy, bounded bypass contract and
  acceptance measurement still required on rohga.

- [Cache-hit prediction ExecPlan](execplans/cache-hit-prediction.md) records
  merged W1 evidence, the outstanding G1 gate and proposed observation-port and
  kache-trial milestones.

- [Archive cache outcomes as XZ ExecPlan](execplans/issue-63-archive-cache-outcomes-as-xz-through-a-timer-friendly-cli.md)
  records the issue #63 implementation phases, the writer and archiver split,
  and the verification plan.

- [Retain closed cache-outcome history ExecPlan](execplans/issue-72-enforce-closed-cache-outcome-retention-independently-of-xz-archiving.md)
  records the issue #72 retention-only operation, the in-place sealed rewrite
  and marker protocol, the cross-firing clock guard and the verification plan.

- [Restore trustworthy cache hit/miss label coverage ExecPlan](execplans/issue-68-restore-trustworthy-cache-hit-miss-label-coverage-and-admission-time-evidence-for-the-prediction-benchmark.md)
  records the issue #68 measured label loss, the admission-time and diagnostics
  implementation, the controlled real-sccache evidence and the host
  before/after limits.

- [Record authoritative admission and label-availability times ExecPlan](execplans/issue-69-record-authoritative-admission-and-label-availability-times-for-cache-prediction-replay.md)
  records the issue #69 timing and correlation contract, its replay and
  reporting integration, the controlled real-sccache evidence and the limits
  that remain with issue #68.

- [Roadmap](roadmap.md) sequences the delivery of accepted RFCs as phases,
  steps and tasks with dependencies and success criteria.

## Requests for comments

- [RFC 0001: FizzBee model of compile admission and cache recovery](rfcs/rfc-0001-fizzbee-model-of-admission-and-recovery.md)
  proposes a formal model of admission and recovery, its safety and liveness
  properties, conformance checks and a gated adoption plan. Accepted 2026-10-18.
- [RFC 0002: Recording and predicting sccache hits for queued
  compiles](rfcs/rfc-0002-cache-hit-prediction.md) proposes recording each
  cached compilation's real outcome, adding an advisory hit prediction to
  status and metrics, and conducting a gated analysis of hit-first admission.
  Accepted 2026-10-23; current collection rules are sccache-specific, while
  prediction and later policy goals may apply to other backends.
- [RFC 0003: Exempting safe rustc queries from compile
  admission](rfcs/rfc-0003-toolchain-query-admission-exemption.md) records the
  package-cache lock hazard and its measured span, the fail-closed query
  contract and its host evidence. It replaces issue #27's reference to a
  nonexistent RFC path.

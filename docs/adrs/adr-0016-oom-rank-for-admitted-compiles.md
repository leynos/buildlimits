# Architectural decision record (ADR) 016: OOM rank for admitted compiles

## Status

Proposed. The decision is implemented on the issue #112 branches (the launch
child first, the compiler shim second); accept this record when that work
merges. It complements the control-plane score that the host configuration sets
on the supervisor and the managed cache server, and it follows
[ADR 006](adr-0006-kache-cache-backend.md) for the in-scope and detached
backend split.

## Date

2026-12-11.

## Context and problem statement

When a builder runs short of memory, the kernel's OOM killer should pick a
compile before the supervisor or the managed sccache server: losing a compile
costs one retry, while losing the control plane stalls every build on the host.

dev-env-rocky sets the supervisor and the server to `oom_score_adj` 100, the
user manager's floor, so their scores cannot go lower. Compiles were not raised
above that floor. `start_scope_argv` sends `PIDs`, `Slice` and `CollectMode`
only, and systemd has no `OOMScoreAdjust` for a scope or a slice (it is a
service property, applied at `exec`). A compile also inherits its launcher's
score, so one started from the supervisor sits at the supervisor's score, level
with the control plane.

Raising a process's score needs no privilege, and neither does raising another
same-user process's; lowering below the current value or the process's
privileged minimum needs `CAP_SYS_RESOURCE`. Score is also inherited across
`fork` and preserved across `exec`.

## Decision drivers

- Every process of an admitted compile must carry the score, including those a
  build tool forks from the compiler.
- A failure to raise the score must be visible and must not cost the build its
  compile.
- The mechanism must not depend on a cache backend.
- The score must be configurable, with a default that clearly outranks the
  control plane.

## Options considered

### Option A: write the launch child's score from the supervisor

`Groups.place` forks a held launch child, which waits at a barrier while the
supervisor moves it into a scope. The supervisor writes
`/proc/<child>/oom_score_adj` before it releases the barrier. The child has not
yet executed the compiler, and the supervisor owns the child, so the pid cannot
have been reused.

This covers the `direct` mode, the `kache` mode (the wrapper and the compiler
it runs are descendants of the child), the sccache client in the group's own
scope, and every `not_cached` compile that runs there when the server is down.
The supervisor can write one journal line on failure, which a child reporting
through its exec error pipe could not do without that line looking like a
failed launch.

### Option B: the launch child lowers nothing and raises its own score

The child writes `/proc/self/oom_score_adj` between the barrier and `exec`.
This needs no supervisor privilege either, but a non-fatal diagnostic has no
channel: the exec error pipe treats any bytes as a failed launch. Rejected.

### Option C: a per-request compiler shim

The compiler shim from issue 107 runs for every sccache probe and for a real
miss compile, which sccache runs as a direct child of its server and therefore
at the server's score. A shim could write `/proc/self/oom_score_adj` before it
`exec`s the real compiler. It is the only way to reach that miss compile
without sampling the server's control group. It is not available on `main`
until that work merges, and it cannot cover work that never passes through it.

### Option D: sample the server's control group and raise each compile root

The supervisor already counts compiler trees in the server's control group. It
could raise each root's score on every poll. This is racy for short compiles,
and a compile that allocates quickly is the one that matters. Rejected in
favour of C.

### Option E: per-scope `MemoryMax` and `OOMPolicy`

An optional hardening named by the issue. It changes failure semantics for
every build, so it needs its own decision and is out of scope here.

## Decision outcome

Adopt Option A for every compile in a group's scope, and Option C for the
compile an sccache server runs on a cache miss.

- `buildlimits.oom_rank.raise_score(pid, target)` reads the current score and
  writes `target` only when the current score is lower. It never lowers a score.
- `Groups.place` calls `OomRanker.rank` for the launch child once the scope has
  confirmed membership and before the barrier is released. The supervisor and
  the cache server are never written to.
- The target is `compiler_oom_score_adj` in `supervisor.toml`, default 800,
  valid from 0 to 1000. A negative score would rank a compile below the control
  plane and needs privilege, so it is refused at load. A value at or below the
  score a compile inherits changes nothing for it: the supervisor's score for
  the launch child, the cache server's for a miss. A target of 0 still raises a
  launch child's negative inherited score to 0, and turns miss ranking off.
- A failed write returns `False`, never raises, and is journalled once per
  supervisor process:
  `group <id>: cannot raise oom_score_adj to <n>: <reason>;
  compiles keep their inherited score (not logged again)`.
  A host that refuses the write refuses it for every compile, so one line is
  the signal and a line per compile would only bury it.
- The count is not lost with the line. `OomRanker` calls an optional
  `failure_observer` with a bounded reason on every failed ranking, and the
  supervisor wires it to one `oom_rank_failure` metric record, following the
  `DrainLoop.failure_observer` precedent. The record's fields are the closed
  token `oom_rank_reason` (`denied`, `gone`, `invalid` or `other`, chosen from
  the errno alone) and the running count `oom_rank_refusals`, so no path, pid
  or group identifier reaches the journal. `build-limits-metrics` reports
  `oom_rank_failure_count` and `oom_rank_failures` under `transitions`.

### The cache-miss compile

sccache 0.14.0 runs a miss as a direct child of its server, outside the group's
scope, so it inherits the server's score (100). Option A cannot reach it, so
the compiler shim from [ADR 014](adr-0014-per-request-cache-outcome-labels.md)
ranks it, and the shim is now used in `sccache` mode whether or not outcomes
are recorded: If compiler resolution or shim installation fails, sccache
remains enabled under
[ADR 014, decision D2](adr-0014-per-request-cache-outcome-labels.md). That miss
then runs with the score inherited from the cache server. This fallback
preserves cache availability and is reported once per reason.

- The supervisor adds `BUILD_LIMITS_OOM_SCORE_ADJ` (the score) and
  `BUILD_LIMITS_OOM_REPORT` (a path) to a cached launch's environment. Neither
  starts with `CARGO_`, so sccache does not hash them; a real-sccache test
  shows a different score still hits. A caller's own copy of either is removed.
- On the real compile (`--out-dir`, no `--print`) the shim reads
  `/proc/self/oom_score_adj` and, only if the score is lower, writes the
  target. It writes through its own redirection, so it ranks itself, and the
  compiler it then `exec`s and everything that forks inherit the score. A probe
  is never ranked. Every step fails open and the shim removes both variables,
  so the compile's status and environment are unchanged.
- The supervisor creates an empty report. The shim appends a bounded reason
  line for each refused write from a writer-only subshell capped at 1 KiB, so
  the compiler does not inherit the file-size limit. The supervisor reads at
  most 512 bytes per poll, up to 1 KiB over the report's lifetime, and retains
  a partial trailing line for the next poll. This counts complete report
  records once across concurrent appends and poll boundaries. Before its final
  gauges and terminal record, shutdown performs at most two further 512-byte
  reads within that same lifetime limit. It does not wait for future writers,
  and late or exhausted-channel observations can still be lost. Preparation
  also allocates a one-byte reserve file. When an append fails, the shim
  truncates the reserve to signal one overflow refusal without allocating data;
  polling observes that signal once. After the report and reserve have both
  been consumed, later refusals may not be observable. Losing both channels can
  also prevent observation. The supervisor journals the refused score once.
  Failure to prepare the report produces a separate, once-only channel warning;
  later requests retry preparation. The shim keeps compiler stderr free of
  warnings because sccache can replay that output on hits. A request that
  cannot be wrapped (a rustup proxy, a name other than `rustc`) is journalled
  once per reason.
- Ranking does not depend on recording. `RequestLabels` takes a `Ranking` and a
  process ID for recording. `RankingOnly` creates no marker, labels nothing,
  and does no file system work until its first request. A
  `compiler_oom_score_adj` of 0 turns cache-miss ranking off, so it installs no
  shim unless outcome recording needs one.
- The shim format moves to 9, so a changed script gets a new path and a live
  shim is never rewritten.

### Behaviour change: the shim wraps every sccache compile

Before this decision the shim ADR 014 introduced was used only while
`cache_outcomes = "record"`. From this decision it wraps every `rustc` compile
in `sccache` mode, whether or not outcomes are recorded. Operators see:

- A new generated script under `$XDG_RUNTIME_DIR/buildlimits/shims` on a host
  that never recorded outcomes, and a new path (and so one compiler-path change
  for sccache) when the shim format changes.
- About 2 ms of shell per compiler call, measured in ADR 014's spike, on
  every request.
- Two extra variables, `BUILD_LIMITS_OOM_SCORE_ADJ` and
  `BUILD_LIMITS_OOM_REPORT`, in the cached launch's environment. They are
  removed by the shim and are not part of the cache key.
- A request that cannot be wrapped (a rustup proxy the adapter could not
  resolve, a compiler not named `rustc`) now writes one journal line per
  reason, where it was previously silent unless recording. ADR 014 D2 preserves
  the cache route on resolution and shim installation failures. In that case
  the ranked client cannot propagate its score to a miss run by the server.
  That compile inherits the server score. A marker failure alone does not
  remove a working ranking shim.
- No change to hit, miss or fallback behaviour, to the cache, or to outcome
  records.

Setting `compiler_oom_score_adj = 0` installs no shim unless outcome recording
is on, which restores the previous behaviour exactly. The launch child then
keeps the supervisor's score, unless that is negative: a score of 0 raises
nothing else. There is no setting that ranks the launch child but leaves the
shim out; kache and direct modes never use the shim.

### Reporting boundaries (30 December 2026)

Keep ranking independent of outcome recording. Publish `shim_rank_fallback`
with closed `shim_rank_reason` and running `shim_rank_fallbacks` when a ranked
launch cannot receive its shim. Publish `rank_report_failure` with closed
`rank_report_operation` (`prepare`, `primary`, `reserve`), closed
`rank_report_category` (`missing`, `denied`, `other`) and running
`rank_report_failures` for report failures. Use info priority for these events
and retain bounded warning-priority operator diagnostics. With
`journal_success_records = "summary"`, the default, neither event is written:
the `gauges` record carries the running totals instead (see
[ADR 003](adr-0003-bounded-restart-tracing.md)). Neither event includes paths,
process IDs or free-form exception text. Loss of both report channels remains a
blind spot, and lifetime budget exhaustion can hide later refusals. These
observations do not make reporting durable or unconditional.

Name report consumption explicitly as `take_new`, and keep observation
collection separate from refusal delivery. Centralize shim warning budgets in
the injected reporter. The application root binds the warning destination for
preparation, polling, fallback and marker-start diagnostics, including a
ranking-only replacement after marker-start failure. Counter delivery and
warning budgets share one reporter so counting precedes a bounded warning.
Carry fallback reasons explicitly on the unwrapped launch result. Keep
`RankedLaunch` as the sole ranking-only result. Inject the reporter's warning
sink once at construction, with no source-level overrides. Marker startup takes
its sink only from the same `LabelSetup` projection. Name the source command
`prepare_and_compose` so report preparation and launch composition are visible
at the call site. The lower-level shim composer keeps its existing API. The
launch ranker also serves direct compiles without a shim. It owns the launch
warning and reports a failed observer once while preserving refusal counting
and compiler continuation.

Retain one generated executable for ranking, refusal reporting and marker
publication. The fragments deliberately share compile/probe classification, and
marker identity must still name the process that execs the compiler. Separate
ranking-only, marker-only and refusal-path tests validate these policies.
Splitting them into separate processes would change that identity. Format 9
normalizes decimal score strings before comparison or writing procfs and
rejects out-of-range values before touching the score. It uses a new shim path
so existing compiles retain their original executable.

### Cache-miss ranking is best effort (31 December 2026)

A build that runs unranked is better than a build refused.
[ADR 014, decision D2](adr-0014-per-request-cache-outcome-labels.md) stands:
when the shim cannot be installed, the compile still runs, with the score it
inherits. Reporting is best effort too. Losing both report channels may hide a
refusal, and saturation may cap the count.

Guaranteed: the compile runs whatever happens to ranking or its reporting, and
ranking never lowers an inherited score. Not guaranteed: that every cache-miss
compile is ranked, that every refusal is reported, or that the reported count
is complete. An operator verifies a live compile by reading
`/proc/<pid>/oom_score_adj`, as the users' guide describes.

## Consequences

- Under memory pressure a ranked compile that runs in a group's scope, and
  everything it forks, is a more likely victim than the supervisor and the
  cache server. The kernel also weighs memory use, so this is a preference.
- A cache hit costs nothing: the client in the scope is ranked, and it does no
  compilation.
- Raising a score is permitted only for same-user processes, so the supervisor
  and its launch children must share a user, which is already the deployment.
- The unit tests give the ranker a stand-in `/proc` through its `proc_root`
  field and the acceptance suite reads `/proc/<pid>/oom_score_adj` of real
  compilers under a real user manager.

## Known risks and limitations

- A compile the shim cannot wrap (a rustup proxy that the adapter could not
  resolve) keeps the server's score; the supervisor says so once.
- A kernel or container that denies writes to `oom_score_adj` leaves every
  compile at the inherited score; the one journal line names the reason.
- A score of 1000 makes a compile the likeliest victim of any OOM kill that can
  reach it, including a compile that is nearly finished. A kill confined to
  another cgroup cannot reach it. 800 leaves headroom above the control plane
  without that.

# Architectural decision record (ADR) 016: OOM rank for admitted compiles

## Status

Proposed. The decision is implemented on the issue #112 branches (the launch
child first, the compiler shim second); accept this record when that work
merges. It complements the control-plane score that dev-env-rocky issue 501
sets on the supervisor and the managed cache server, and it follows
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
  supervisor's own score changes nothing.
- A failed write returns `False`, never raises, and is journalled once per
  supervisor process:
  `group <id>: cannot raise oom_score_adj to <n>: <reason>;
  compiles keep their inherited score (not logged again)`.
  A host that refuses the write refuses it for every compile, so one line is
  the signal and a line per compile would only bury it.

### The cache-miss compile

sccache 0.14.0 runs a miss as a direct child of its server, outside the group's
scope, so it inherits the server's score (100). Option A cannot reach it, so
the compiler shim from [ADR 014](adr-0014-per-request-cache-outcome-labels.md)
ranks it, and the shim is now used in `sccache` mode whether or not outcomes
are recorded:

- The supervisor adds `BUILD_LIMITS_OOM_SCORE_ADJ` (the score) and
  `BUILD_LIMITS_OOM_REPORT` (a path) to a cached launch's environment. Neither
  starts with `CARGO_`, so sccache does not hash them; a real-sccache test
  shows a different score still hits. A caller's own copy of either is removed.
- On the real compile (`--out-dir`, no `--print`) the shim reads
  `/proc/self/oom_score_adj` and, only if the score is lower, writes the
  target. It writes through its own redirection, so it ranks itself, and the
  compiler it then `exec`s and everything that forks inherit the score. A probe
  is never ranked. Every step fails open and the shim removes both variables,
  so the compile's status, streams and environment are unchanged.
- A refused write makes the shim create the report file once, if it does not
  exist. The supervisor looks for it when a group ends and journals one line
  (`the compiler shim could not raise oom_score_adj to <n>; cache-miss
  compiles keep the cache server's score (not logged again)`).
  A request that cannot be wrapped (a rustup proxy, a name other than `rustc`)
  is journalled once per reason.
- Ranking does not depend on recording. `RequestLabels` takes a `Ranking` and an
  `is_recording` flag; without recording it creates no marker, labels nothing,
  and does no file system work until its first request. A
  `compiler_oom_score_adj` of 0 would raise nothing, so it installs no shim.
- The shim format moves to 2, so a changed script gets a new path and a live
  shim is never rewritten.

### Behaviour change: the shim wraps every sccache compile

Before this decision the shim ADR 014 introduced was used only while
`cache_outcomes = "record"`. From this decision it wraps every `rustc` compile
in `sccache` mode, whether or not outcomes are recorded. Operators see:

- A new generated script under `$XDG_RUNTIME_DIR/buildlimits/shims` on a host
  that never recorded outcomes, and a new path (and so one compiler-path change
  for sccache) when the shim format moves from 1 to 2.
- About 2 ms of shell per compiler call, measured in ADR 014's spike, on
  every request.
- Two extra variables, `BUILD_LIMITS_OOM_SCORE_ADJ` and
  `BUILD_LIMITS_OOM_REPORT`, in the cached launch's environment. They are
  removed by the shim and are not part of the cache key.
- A request that cannot be wrapped (a rustup proxy the adapter could not
  resolve, a compiler not named `rustc`) now writes one journal line per
  reason, where it was previously silent unless recording.
- No change to hit, miss or fallback behaviour, to the cache, or to outcome
  records.

Setting `compiler_oom_score_adj = 0` installs no shim unless outcome recording
is on, which restores the previous behaviour exactly. It also stops raising the
launch child, because a score of 0 raises nothing above the supervisor's own.
There is no setting that ranks the launch child but leaves the shim out; kache
and direct modes never use the shim.

## Consequences

- Under memory pressure the kernel prefers any compile that runs in a group's
  scope, and everything it forks, to the supervisor and the cache server.
- A cache hit costs nothing: the client in the scope is ranked, and it does no
  compilation.
- Raising a score is permitted only for same-user processes, so the supervisor
  and its launch children must share a user, which is already the deployment.
- The unit tests replace `/proc` with a stand-in and the acceptance suite reads
  `/proc/<pid>/oom_score_adj` of real compilers under a real user manager.

## Known risks and limitations

- A compile the shim cannot wrap (a rustup proxy that the adapter could not
  resolve) keeps the server's score; the supervisor says so once.
- A kernel or container that denies writes to `oom_score_adj` leaves every
  compile at the inherited score; the one journal line names the reason.
- A score of 1000 makes a compile the first victim of every OOM kill on the
  host, including a compile that is nearly finished. 800 leaves headroom above
  the control plane without that.

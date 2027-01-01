# Migrating to 0.2.0

This guide is for maintainers moving a checkout from buildlimits 0.1.0 to
0.2.0. The release adds the FizzBee model check: a model of admission and
recovery, a pinned checker, and a `modelcheck` command that judges the model's
results. It also adds an opt-in, offline benchmark that compares cache-hit
predictors against the outcomes this host has already recorded; where that
history holds no admission times, so no predictor can be scored, it reports
insufficient data rather than a result. A timer-facing archiver,
`build-limits-outcome-archive`, moves closed cache-outcome history into
verified XZ archives and applies the retention policy; it too is opt-in, and a
host that writes none of its keys keeps the single-file store it has today. The
same command also gains a `retain` subcommand that enforces retention without
archiving sealed sources. The wheel still contains only `buildlimits`, and no
existing threshold or configuration key changes, and the status document's
changes are additive, among them a `units` object (below) and `queued_gating`
and `queued_ordinary` in its `admission` object. The retention and archive keys
are new and optional, and the report, state, status and metric additions are
additive: `labelled`, `label_rate` and the status line
`N labelled of M outcomes` (see
[Per-request cache-outcome labels](#per-request-cache-outcome-labels)),
`operation`, `clock_skew`, `clock_baseline_unreadable`, `clock_boot_state`,
`sealed_replacing`, `baseline_written`, `markers_cleared`, `sealed_repair` and
`stale_marker`, the `maintenance_state_written`, `maintenance_baseline_written`
and `maintenance_markers_cleared` event fields, the `retention_run` event and
the `last-retain.json` document. A reader that ignores the new fields sees the
same values it did before.

The supervisor's journal does change. A plain line per admission and per clean
finish is no longer written by default, and repeated drain successes are
summarized, so a reader that counts those lines or expects one per compile sees
less. A new variable, `BUILD_LIMITS_ROUTINE_LINES`, restores the routine lines.
An operator who only runs the supervisor and never reads its journal by hand
still has nothing to do.

Supervisor stop reporting is additive. Slow and blocked stops add status,
metrics, and journal details. The supervisor continues waiting until running
work is accounted for, regardless of report stage. See
[A stop that takes long](users-guide.md#a-stop-that-takes-long).

A compile now normally ranks above the control plane for the kernel's OOM
killer. The supervisor tries to raise each admitted compile's `oom_score_adj` to
`compiler_oom_score_adj`, which defaults to 800, before the compiler is
released. Under memory pressure this makes a compile a more likely victim than
the supervisor and the cache server, but it is a preference, not a guarantee:
the kernel also weighs each process's memory use. The default needs no operator
action, and a host that wants another score sets `compiler_oom_score_adj`
between 0 and 1000. If the host refuses the write, the compile still runs at
its inherited score and the supervisor writes one journal line,
`cannot raise oom_score_adj`; the `oom_rank_failure` event counts each refusal
observed through the bounded report and reserve channels. After both channels
are consumed, later refusals may go unreported. See
[Rank compiles for the OOM killer](users-guide.md#rank-compiles-for-the-oom-killer)
and [ADR 016](adrs/adr-0016-oom-rank-for-admitted-compiles.md).

In `cache_mode = "sccache"`, the generated compiler shim also attempts to raise
a cache-miss compile to the configured score. A cache hit is not ranked by the
shim. If the shim cannot be installed or cannot write the score, the supervisor
keeps sccache enabled; the miss then runs with the score inherited from the
cache server. Shim setup failures warn once per reason. Refused score writes
produce one separate warning per supervisor when reporting succeeds, beginning
`the compiler shim could not raise oom_score_adj`. This preserves cache
availability and does not require an operator action by default. Setting
`compiler_oom_score_adj = 0` stops ranking cache-miss compiles, and disables
the shim when outcome recording is off. The launch child then keeps the score
that it inherits, except that a negative one is still raised to zero. Ranking
applies with outcome recording both enabled and disabled. A miss adds a shell
shim, a read of `/proc/self/oom_score_adj` and a write when the requested score
is higher. A diagnostic run on 30 December 2026 alternated 41 direct and 41
shim invocations of an executable shell stub. Median elapsed times were 7.230
ms and 15.178 ms, a difference of 7.947 ms. The host was serving concurrent
work. This local overhead sample supplies no latency bound. Cache hits execute
no miss compiler. Metrics retain each observed refusal, with warning priority
for the first and each hundredth refusal and info priority for the others.

The model-check design is recorded in
[ADR 008](adrs/adr-0008-model-check-outside-the-wheel.md); the operator-facing
behaviour is described under
[Check the admission model](users-guide.md#check-the-admission-model) and
[Routine journal lines](users-guide.md#routine-journal-lines).

## What changes

| Area               | In 0.1.0                                          | In 0.2.0                                                                                                                             |
| ------------------ | ------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| Wheel contents     | `buildlimits`                                     | `buildlimits` (unchanged)                                                                                                            |
| Source tree        | `buildlimits/`, `tests/`                          | Adds `modelcheck/` and `models/`                                                                                                     |
| Make targets       | Build, test, lint, release                        | Adds `fizzbee`, `model-fidelity`, `model-check` and `outcome-archive-bench`                                                          |
| Command line       | `build-limits-*` scripts                          | Adds `python -m modelcheck check` and `drift`, and `build-limits-outcome-archive` with its `run`, `retain` and `inspect` subcommands |
| Configuration      | Supervisor keys as documented                     | Adds optional `cache_outcomes_max_*` and `cache_outcomes_archive_*` keys                                                             |
| Store layout       | One active `cache-outcomes.jsonl`                 | Adds sealed and archive segments when archiving is enabled                                                                           |
| Dependencies       | Runtime and development set                       | Unchanged; the checker is an external pinned binary                                                                                  |
| CI                 | Pull-request and release                          | Adds a fidelity job per pull request and a nightly run                                                                               |
| Journal lines      | One line per admission and per finish             | Routine lines only when requested                                                                                                    |
| Drain release      | A token after verified stopped-and-empty only     | A live surplus must persist across successful readings for five seconds; verified stopped-and-empty still releases immediately       |
| Drain progress     | One `drain_progress` record per drain success     | Repeated successes summarized                                                                                                        |
| Journal priority   | Every record and line at priority 6               | Fault, recovery and archive states at warning, error or notice; see [Journal priorities](users-guide.md#journal-priorities)          |
| Status units       | Supervisor state only                             | Adds failed `buildlimits-*` units and pending jobs (`units` in `--json`)                                                             |
| Journal switch     | None                                              | Adds `BUILD_LIMITS_ROUTINE_LINES`                                                                                                    |
| Prediction         | None                                              | Adds opt-in `predict-dataset` and `predict-benchmark`                                                                                |
| OOM ranking        | A compile inherits its launcher's `oom_score_adj` | Raised where possible to `compiler_oom_score_adj` (default 800)                                                                      |
| Priority admission | FIFO admission only                               | Adds optional `admission_priority` (`off` by default, or `gating`) and `priority_max_bypass` (default 4, range 1 to 1000)            |
| Cache labels       | Counter-window labels only                        | Adds per-request labels, store format version 6 and the `labelled` and `label_rate` fields                                           |
| Stop reporting     | No staged stop progress                           | Adds `stop_stage`, `stop_progress` and staged status, metrics and journal reporting; slow and blocked stops do not cancel work       |

_Table 1: What 0.2.0 adds._

### Priority admission

Two optional configuration keys add opt-in priority admission. The default
`admission_priority = "off"` keeps FIFO admission. Set it to `"gating"` to
prioritize proc-macro compiles, build-script binaries and build-script feature
probes. `priority_max_bypass` defaults to 4 and accepts values from 1 to 1000.
It bounds how many admissions may pass an older request.

The change is additive to the reporting interfaces. `request_admitted` and
`request_finished` records may include the `priority_class` field, and the
status document's `admission` object adds `queued_gating` and
`queued_ordinary`. See
[Admit gating compiles first](users-guide.md#admit-gating-compiles-first) and
[ADR 017](adrs/adr-0017-priority-admission-for-gating-compiles.md).

A cached group's `SERVER_DRAIN` token is now returned when the live sccache
server shows no compiler work beyond what the other cached groups can own,
without stopping the server. Start-up and the recovery transaction still
require a verified stopped and empty service. The `drain_fault` text and the
release journal wording change accordingly, and the `drain_operation` metric
label for the live probe is now `drain_probe` (`accounted_cache` remains
accepted for journals recorded before the change). Automation should keep
keying on `drain_fault_kind`, `server_drain` and the recovery outlook rather
than on the free text. The decision and its residual risks are recorded in
[ADR 012](adrs/adr-0012-attributed-server-drain-release.md), with the operator
procedure in the
[users' guide](users-guide.md#recover-a-retained-managed-cache).

The source distribution includes `modelcheck/` and `models/`. That is
deliberate: the model is verification apparatus that a maintainer reads, and
the package metadata does not change.

## Per-request cache-outcome labels

With `cache_outcomes = "record"` and `cache_mode = "sccache"`, each cached
request is now labelled from its own evidence instead of a counter window
([ADR 014](adrs/adr-0014-per-request-cache-outcome-labels.md)). Nothing needs
configuring; a host that records outcomes picks the change up with the release.
What an operator may notice:

- **Store format version 6.** Rows may carry the attribution `request` and the
  reasons `shim_unreported` and `exit_unknown`. Version 5 and older history
  stays readable. Before the first version 6 row, a restart seals an older
  active file in segmented mode and rewrites it in place in unsegmented mode.
  In segmented mode, a file within the segment size whose rows have expired is
  compacted instead, and an oversized file is sealed even then. A reader at
  version 5 refuses a version 6 document as `version_mismatch`, so upgrade
  readers before writers.
- **Status and metrics.** The status line reports `N labelled of M outcomes`
  and the counts of requests that fell back to the counter window, by reason
  (listed in the users' guide under "Why a request fell back"). The metrics
  report's `cache_outcomes` section gains `labelled` and `label_rate`.
- **Files.** The supervisor writes a small shell shim per concrete `rustc` under
  `$XDG_RUNTIME_DIR/buildlimits/shims` and one marker file per live group under
  `$XDG_RUNTIME_DIR/buildlimits/markers`, and clears leftover markers at
  start-up. Nothing is written to the sccache directory, and no sccache restart
  is needed.
- **Rustup proxies.** A request whose compiler is a rustup proxy costs the
  adapter one `rustc --print sysroot` call (about 31 ms) before admission. A
  concrete compiler costs nothing.

Rolling back needs no data change beyond restoring a version 5 store, as for
any store version bump.

## Prerequisites

Model checking runs on x86-64 Linux. The Python baseline is 3.14, the same as
the package's, and the tooling uses only the standard library plus packages
already in the development group. Install `uv` if it is absent, then create the
environment once:

```bash
make build
```

The checker installer needs GNU `make`, `curl`, `tar` with gzip support,
`sha256sum` and `flock` from util-linux. A network connection is needed only
the first time, unless the pinned version or digest changes.

## Upgrade steps

1. Update the checkout and rebuild the environment:

   ```bash
   git pull
   make build
   ```

2. Fetch and verify the pinned checker:

   ```bash
   make fizzbee
   ```

   The target downloads the release named by `FIZZBEE_VERSION`, checks it
   against `FIZZBEE_SHA256`, unpacks it into a content-addressed directory
   under the user cache, and links `.tools/fizzbee` at the worktree root. A
   failed download or a digest mismatch installs nothing: the partial asset is
   removed, no cache entry is written, and the link is not created. A cache
   entry and link left by an earlier successful install are not removed, so a
   later run still finds the last verified checker rather than a partial one.
   The binary is never committed and never installed system-wide.

3. Run the cheap check, which compares the model's `# maps:` annotations with
   the production package:

   ```bash
   make model-fidelity
   ```

   It finishes in seconds and runs on every pull request.

4. Run the full matrix when a change touches admission or recovery:

   ```bash
   make model-check
   ```

   It takes minutes. Each configuration's expectations are judged, and
   `--fixpoint` re-runs every configuration that should pass at twice its
   declared `max_actions` bound, so a run truncated at its bound is reported
   rather than passed.

5. If a job needs the tool directly, invoke it through `uv run` so it uses the
   environment `make build` created:

   ```bash
   uv run python -m modelcheck check models/admission/coupling --fizz .tools/fizzbee/fizz
   uv run python -m modelcheck drift models/admission/coupling
   ```

   `--json PATH` writes the judgements as JSON, `--save-traces` keeps each
   counterexample's normalized trace under the model's `traces/` directory, and
   `--only CONFIG[:PROPERTY]` narrows the report without narrowing the check.

6. If a script or a habit depends on the supervisor's per-request journal
   lines, restore them with a drop-in and restart the supervisor at a quiet
   point:

   ```ini
   [Service]
   Environment=BUILD_LIMITS_ROUTINE_LINES=1
   ```

   Admissions and clean finishes then reappear at debug priority, so
   `journalctl --user --priority info` still hides them. Failed, signalled and
   unstartable compiles were never suppressed, and a reader that needs only
   those needs no change. See
   [Routine journal lines](users-guide.md#routine-journal-lines).

7. Optionally run the offline hit-predictor benchmark:

   ```bash
   make predict-dataset
   make predict-benchmark
   ```

   The targets wrap `build-limits-predict-dataset` and
   `build-limits-predict-benchmark`. Both are opt-in and offline: they read the
   history the outcome recorder has already written and produce
   `build/predict/history.jsonl`, `results.json`, `results.md` and
   `timings.json`. They change no admission, cache-composition, scheduling or
   token-accounting behaviour, and no operator action is required. See
   [Compare offline hit predictors](users-guide.md#compare-offline-hit-predictors).

8. Optionally provision the outcome archiver and its timer. Recording must
   already be enabled: every `cache_outcomes_*` retention key requires
   `cache_outcomes = "record"`, and validation rejects one written while
   recording is off. Set the recording setting and the history budget the
   archiver should retain before enabling the timer:

   ```toml
   # ~/.config/buildlimits/supervisor.toml
   cache_outcomes = "record"
   cache_outcomes_max_bytes = 15000000000
   ```

   Restart the supervisor so its writer reads the new policy. The settings are
   loaded at startup, so a supervisor already running with the legacy policy
   keeps compacting in place instead of sealing segments for the archiver:

   ```bash
   systemctl --user restart buildlimits-supervisor.service
   ```

   Then install the user service and timer described under
   [Archive cache-outcome history](users-guide.md#archive-cache-outcome-history).
   A budget above the 12 MiB legacy bound, or a budget of `0` that disables
   the byte bound, turns on the segmented store: the writer seals the active
   file at the segment bound instead of compacting it in place, and the
   archiver turns each closed segment into a verified XZ archive. Neither
   changes admission or token accounting, and a host that writes none of the
   retention keys keeps its single-file store.

9. Optionally provision the retention-only timer. It runs
   `build-limits-outcome-archive retain`, which applies the same
   `cache_outcomes_max_*` bounds without compressing sealed history, so a host
   that wants the bounds enforced without paying for XZ can run it on its own.
   The archive timer and the retention timer are independently optional: they
   need only the shared recording and retention configuration, and neither
   requires the other's service or report. They take the same archive lock, so
   the two timers cannot interleave, and a firing that cannot take the lock
   reports `busy`. The service and timer are described under
   [Enforce retention without archiving](users-guide.md#enforce-retention-without-archiving).

10. Where drain journal lines are parsed or drive alerts, teach the parser to
    accept the new `settle_started`, `settle_restarted` and `settle_released`
    info lines. Allow for the five-second settle period before alerting.

## What does not need to change

Existing configurations keep FIFO admission. Only setting
`admission_priority = "gating"` changes the order. Cache composition and
cancellation are unchanged. Token accounting changes in one respect. A cached
group's `SERVER_DRAIN` token now returns when attribution shows the visible
work fits within what the other cached groups can own and that live surplus
persists across successful readings for five seconds. This adds five seconds to
an ordinary live release, plus any delay until the next poll. Tokens return
oldest group first, so a group waits longer if an older group starts to settle
while it waits. A failed reading or a reading that loses the surplus restarts
the interval. Do not use five seconds plus one poll as an alert deadline.
Verified stopped-and-empty evidence still releases immediately. The server does
not need to stop (the "Drain release" row above and the
[users' guide](users-guide.md#recover-a-retained-managed-cache)).

The `server_drain_settle` metric counts groups under the matching info-line
name. `settle_seconds` records elapsed time and `settling` counts groups still
waiting. The `settle_reason` values are `selected` for a new wait, `failed` or
`unselected` for an interrupted wait, and `settled` or `verified_empty` for
release. Unchanged polls emit nothing.

Offline predictors read recorded outcomes and write their own reports. The
prediction targets change nothing unless they run. The journal change and the
drain release are the changes an operator sees without opting in; the segmented
store and the archiver start only when the history budget is raised above its
12 MiB default or set to `0`, which disables the byte bound.

Resetting recorded outcomes is unchanged while the store keeps its default
shape: stop the supervisor and delete `cache-outcomes.jsonl`. Once archiving is
enabled, a complete reset also removes `cache-outcomes.seq`,
`cache-outcomes.sealed/` and `cache-outcomes.archive/`, as
[Archive cache-outcome history](users-guide.md#archive-cache-outcome-history)
describes.

## Exit statuses

Both commands distinguish a wrong model from a tool that could not run.

| Status | Meaning                                                                                           |
| ------ | ------------------------------------------------------------------------------------------------- |
| `0`    | Every expectation was met, or `drift` found a clean report.                                       |
| `1`    | An expectation was unmet, a fixpoint comparison grew, or `drift` found an unmapped or stale path. |
| `2`    | The tool could not run: a usage error or an input it cannot interpret.                            |

_Table 2: Exit statuses of `python -m modelcheck`._

`check` and `drift` share the statuses but ask different questions. `drift`
reports `0` when the model accounts for every production path it names, and `1`
when the report names a path the inventory does not hold (stale) or an
inventory item the model neither maps nor excludes (unmapped).

A `2` is never folded into `1`. A checker that never started is different: the
command did run, so the matrix records an error judgement naming the reason and
the status is `1`. With `--fixpoint`, a run that should pass and did not is
reported and then ends the command with `2`, so a script that treats `1` and
`2` differently should not assume a checker failure keeps the status at `1`.

## Generated artefacts

A run copies its specification into a fresh directory under the git-ignored
`.model-check/` and writes its output there, so the run itself writes no
tracked file. Deleting `.model-check/` is always safe. `make model-check` also
writes `.model-check/coupling.json` and `.model-check/transaction.json`, which
the end-to-end tests read.

`--save-traces` is the one declared exception: it keeps each counterexample's
normalized path under `models/admission/<half>/traces/`, which is deliberately
not git-ignored so a maintainer reviews the paths as diffs. After a run those
files show up as untracked until they are committed or removed. A failed
comparison's counterexample is kept there too, named
`<configuration>-fixpoint-<stage>.json`, so it does not overwrite the matrix's
trace for the same configuration.

The JSON record names the kind of result each failed run produced, and a run
that reported no exploration time of its own carries the time the harness
waited for it under a separate field rather than as the checker's duration.

The outcome archiver writes its latest persisted result beside its archives:
`run` writes `last-run.json` and `retain` writes `last-retain.json`, and both
publish a metric event with the same fields (`archive_run` and `retention_run`
respectively). A firing that cannot install its state leaves the previous
document in place, so check the command's output or the journal for a failure
that was never persisted. Both operations withhold age eviction for one firing
after the wall clock jumps by more than a day relative to `CLOCK_BOOTTIME`, and
report the decision as `clock_skew`.

## Rollback

Rolling back is reverting the checkout to the 0.1.0 tag and rebuilding. That
restores the per-request journal lines as well as removing the model check, so a
`BUILD_LIMITS_ROUTINE_LINES` drop-in is then redundant. The checker cache under
`$XDG_CACHE_HOME/buildlimits/fizzbee/` and the `.tools/fizzbee` link may be
deleted; neither is read by the package. Trace files committed as evidence are
ordinary tracked files and are removed by the same revert.

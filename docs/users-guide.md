# buildlimits user's guide

This guide is for operators of a shared development host and for anyone whose
Cargo builds run through compile admission. It explains what buildlimits does,
how to install and configure it, what a build sees while it waits, and how to
read status, recover a retained cache and interpret metrics. Contributor
workflows live in the [developer's guide](developers-guide.md).

## What buildlimits does

Each supervisor limits participating Cargo builds across worktrees. By default
a fresh installation shares its slots within that supervisor. Independent
supervisors can share one machine-wide pool through Guildmaster. Each
supervisor takes one token per compiler group and returns it only when every
process of that group has exited. Compilations still go through sccache when it
is available.

Cargo reaches the supervisor through two small adapters that it already knows
how to call: one stands in as `RUSTC_WRAPPER`, the other as `RUSTDOC`. Nested
compilations inside an admitted group, such as the ones rustdoc starts, run
directly and never ask for a second token.

Real crate compilations still require a token. `build-limits-rustc` also runs a
small allow-list of toolchain queries without admission: version queries,
selected no-input `--print` queries, Cargo's stdin target-information query,
and those queries behind the recognized Clippy and Dylint workspace drivers.
Cargo's target-information query stays exempt when `RUSTFLAGS` add lint levels
(`-D warnings`, `-W`, `-A`, `-F`, `--cap-lints`), `-C link-arg=…` or
`-C linker=…` (for example `-Clink-arg=-fuse-ld=mold`), nightly `-Zthreads=N`,
`--cfg NAME` or `--cfg 'NAME="value"'`, `--verbose` or `--diagnostic-width=N`.
Any other flag, such as `-C instrument-coverage`, `--check-cfg` or another `-Z`
option, sends that query back to the normal queue. Unknown wrappers, compile
arguments and rustdoc invocations stay on their normal paths. The
[query admission RFC](rfcs/rfc-0003-toolchain-query-admission-exemption.md)
records the exact grammar and its evidence.

| Command                          | Role                                                     |
| -------------------------------- | -------------------------------------------------------- |
| `build-limits-rustc`             | `RUSTC_WRAPPER`: runs one compiler under admission       |
| `build-limits-rustdoc`           | `RUSTDOC`: runs the toolchain's rustdoc under admission  |
| `build-limits-supervisor`        | The per-user admission supervisor, run as a user service |
| `build-limits-status`            | Prints capacity, held tokens, the queue and groups       |
| `build-limits-recover`           | Runs or inspects a managed-cache recovery transaction    |
| `build-limits-metrics`           | Summarizes bounded compile-admission journal metrics     |
| `build-limits-cache-replay`      | Reads the local outcome history for H2 and H3 evidence   |
| `build-limits-outcome-archive`   | Archives or retains closed outcome history under policy  |
| `build-limits-predict-dataset`   | Snapshots recorded outcomes for offline prediction       |
| `build-limits-predict-benchmark` | Compares cache-hit predictors over a snapshot            |

_Table 1: Installed commands._

## Requirements

- Linux with cgroup v2 and a systemd user manager reachable through `busctl`.
  Each admitted compiler group runs in its own transient scope under
  `buildlimits-compilers.slice`.
- For shared admission only, a Guildmaster token pool at `/dev/guild`, readable
  and writable by the user's `guild` group membership.
- Python 3.14 or newer. Admission uses the standard library; the OpenTelemetry
  SDK is the runtime dependency for tracing.
- Optionally, sccache, run as the managed `buildlimits-sccache.service` user
  unit when the supervisor composes compilers with the cache.

## Installation

The package installs as an ordinary Python distribution with ten console
scripts. The [uv](https://docs.astral.sh/uv/) tool installer keeps it isolated
from project environments:

```bash
uv tool install --python 3.14 git+https://github.com/leynos/buildlimits
```

On managed hosts, the `devhost.buildlimits` Ansible collection in
[dev-env-rocky](https://github.com/leynos/dev-env-rocky) provisions everything
around the package: the guildmaster pool and its group membership, the
`supervisor.toml` file, the `buildlimits.slice`, `buildlimits-supervisor` and
`buildlimits-sccache` user units, and the handover of Cargo's wrapper settings.
The collection's role documentation covers provisioning switches, staging and
the maintenance procedures that need privileged access.

## Quick start

For a fresh, unmanaged Linux account, install the wheel with
`uv tool install --python 3.14 /absolute/path/to/buildlimits.whl`, using the
actual distribution filename. The wheel provides the commands. The following
manual setup supplies the user units. It needs a running systemd user manager,
cgroup v2 and a hard descriptor limit of at least 65,536. Check the manager
limit with `systemctl --user show -p DefaultLimitNOFILE`.

Use the default uv tool directory and check that
`~/.local/bin/build-limits-supervisor` exists. Create
`~/.config/buildlimits/supervisor.toml` with the two-slot local configuration in
[Choosing a token pool](#choosing-a-token-pool). No Guildmaster service, group
membership or device is needed. Leave existing managed units and configuration
alone.

In `~/.config/systemd/user/`, create `buildlimits.slice` and
`buildlimits-compilers.slice`. Each needs only a `[Unit]` section with a
`Description=` line naming the slice. In the same directory create
`buildlimits-supervisor.service` with these contents.

<!-- tested-example: buildlimits-local-service -->
```ini
[Unit]
Description=Buildlimits compile admission
Wants=buildlimits-compilers.slice
After=buildlimits-compilers.slice

[Service]
Type=notify
Slice=buildlimits.slice
LimitNOFILE=65536:infinity
ExecStart=%h/.local/bin/build-limits-supervisor --config %h/.config/buildlimits/supervisor.toml
TimeoutStartSec=180
TimeoutStopSec=infinity
KillMode=mixed
Restart=always
RestartPreventExitStatus=2
RestartSec=2
UMask=0077

[Install]
WantedBy=default.target
```

Reload the manager, inspect the effective unit and start the supervisor.

<!-- tested-example: buildlimits-local-activate -->
```bash
systemctl --user daemon-reload
systemctl --user cat buildlimits-supervisor.service
systemctl --user enable --now buildlimits-supervisor.service
build-limits-status --json
```

Check for `healthy` set to true, `pool_backend` set to `local`, a null `device`
and capacity 2. Only then point Cargo at the adapters in
`~/.cargo/config.toml`, preserving any unrelated settings.

<!-- tested-example: buildlimits-local-cargo -->
```toml
[build]
rustc-wrapper = "build-limits-rustc"
rustdoc = "build-limits-rustdoc"
```

Any `cargo build`, `cargo test` or `cargo doc` now waits for a slot when the
machine is busy, and runs as soon as one is free.

## Configuration

### Choosing a token pool

For two concurrent compiler groups on a standalone host, use this file.

<!-- tested-example: buildlimits-local-pool -->
```toml
pool_backend = "local"
slots = 2
cache_mode = "direct"
```

With no file, local admission also applies. A file without `pool_backend` keeps
the legacy Guildmaster behaviour, even if the file is empty. Set
`pool_backend = "guildmaster"` explicitly for deployments sharing `/dev/guild`.
Only this backend accepts `device`. An inaccessible device prevents start-up.
The supervisor never falls back to a local budget if Guildmaster fails. After
start-up, a replaced device and a failed identity check both stop new
admissions. A failed check means the supervisor could not verify the device.
Check the configured path and permissions before assuming it was replaced.
Neither mode counts unwrapped compilers.

Before upgrading, check the deployed configuration on every supervisor,
including the templates in df12-ansible and in any site playbook. For
installations without a file that rely on the shared device, create an empty
file first. Drain all participating builds and detached cache work and stop all
affected supervisors. Install the new version and set the backend explicitly
before restarting. Old versions reject the new key. Check
`build-limits-status --json` on each supervisor before resuming work. Repeat
the drain and stop before changing capacity or backend. To roll back, restore
the shared device, old configuration and old package together.

Local status reports `pool_backend` as `local`, `pool_scope` as `supervisor`,
`capacity_source` as `enforced` and `device` as null. Guildmaster reports
`guildmaster`, `shared`, `configured` and the selected device respectively. Its
`capacity` is the configured slot count. The device enforces its own budget and
cannot report free slots. Readiness describes this supervisor alone and cannot
guarantee that another supervisor has left a slot free.

### Supervisor settings

The supervisor reads `~/.config/buildlimits/supervisor.toml`, or the file named
by `build-limits-supervisor --config PATH`. Every key is optional; a missing
file yields the defaults. Unknown keys and wrongly typed values stop start-up
with exit status 2, and nothing is half-applied.

| Key                                     | Default                                        | Meaning                                                                                                                                                                                                                                                                                               |
| --------------------------------------- | ---------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `pool_backend`                          | See migration above                            | Select `local` or `guildmaster`                                                                                                                                                                                                                                                                       |
| `device`                                | `/dev/guild`                                   | The guildmaster token device                                                                                                                                                                                                                                                                          |
| `slots`                                 | `2`                                            | The pool's configured capacity, reported by status                                                                                                                                                                                                                                                    |
| `socket_path`                           | `$XDG_RUNTIME_DIR/buildlimits/supervisor.sock` | Where the supervisor listens                                                                                                                                                                                                                                                                          |
| `lock_path`                             | `$XDG_RUNTIME_DIR/buildlimits/supervisor.lock` | The singleton lock                                                                                                                                                                                                                                                                                    |
| `compilers_slice`                       | `buildlimits-compilers.slice`                  | The slice that holds every compiler scope; must end in `.slice`                                                                                                                                                                                                                                       |
| `cancel_grace_seconds`                  | `10.0`                                         | Seconds between `SIGTERM` and `SIGKILL` for a terminated group                                                                                                                                                                                                                                        |
| `drain_timeout_seconds`                 | `120.0`                                        | The longest start-up waits for surviving groups to drain                                                                                                                                                                                                                                              |
| `cache_mode`                            | `sccache`                                      | `sccache` composes admitted compilers with the managed cache; `kache` composes them with an unowned kache daemon; `direct` runs them without a cache. See [Choose a cache backend](#choose-a-cache-backend)                                                                                           |
| `cache_outcomes`                        | `off`                                          | `record` opts in to observation-only cache outcome recording; it requires `cache_mode = "sccache"`                                                                                                                                                                                                    |
| `cache_outcomes_max_age_days`           | `30`                                           | Oldest retained outcome age in days; `0` disables age eviction                                                                                                                                                                                                                                        |
| `cache_outcomes_max_bytes`              | `12582912` (12 MiB)                            | Logical uncompressed bytes retained across active, sealed and archived history; `0` disables the byte bound and requires segmentation. The default is the legacy 12 MiB bound                                                                                                                         |
| `cache_outcomes_max_records`            | `0`                                            | Cap on retained rows across active and archived history: the planner counts the active file's rows and evicts the oldest closed history to meet it, and the writer applies it to the active file on compaction. `0` keeps the legacy 10,000-row cap in legacy mode and means no cap in segmented mode |
| `cache_outcomes_archive_headroom_bytes` | `25165824` (24 MiB)                            | Temporary disk space an archive run may use; never counted against retained bytes. Must hold at least one 12 MiB segment                                                                                                                                                                              |
| `cache_outcomes_archive_preset`         | `6`                                            | XZ preset from 0 (fastest) to 9 (smallest)                                                                                                                                                                                                                                                            |
| `sccache_executable`                    | `sccache`                                      | The sccache client used in `sccache` mode                                                                                                                                                                                                                                                             |
| `sccache_unit`                          | `buildlimits-sccache.service`                  | The managed cache's user unit                                                                                                                                                                                                                                                                         |
| `sccache_socket`                        | `$XDG_RUNTIME_DIR/buildlimits/sccache.sock`    | The managed cache's socket                                                                                                                                                                                                                                                                            |
| `admission_priority`                    | `off`                                          | `off` keeps first-in, first-out admission; `gating` lets proc-macro and build-script compiles overtake ordinary ones; see [Admit gating compiles first](#admit-gating-compiles-first)                                                                                                                 |
| `priority_max_bypass`                   | `4`                                            | How many times a request may be overtaken before it is protected; 1 to 1000, inert while `admission_priority` is `off`                                                                                                                                                                                |
| `cache_recovery`                        | `starved`                                      | `starved` or `manual`; see [Recover a retained managed cache](#recover-a-retained-managed-cache)                                                                                                                                                                                                      |
| `recovery_marker`                       | `$XDG_RUNTIME_DIR/buildlimits/cache-recovery`  | The restart barrier the managed cache unit honours                                                                                                                                                                                                                                                    |
| `kache_executable`                      | `kache`                                        | The kache client used in `kache` mode; see [Choose a cache backend](#choose-a-cache-backend)                                                                                                                                                                                                          |
| `kache_socket`                          | **required** in `kache` mode                   | The separately managed kache daemon's socket, exported as `KACHE_SOCKET_PATH`; there is no default                                                                                                                                                                                                    |
| `kache_cache_dir`                       | unset                                          | The kache store, exported as `KACHE_CACHE_DIR` and checked by health                                                                                                                                                                                                                                  |
| `compiler_oom_score_adj`                | `800`                                          | The `oom_score_adj` each admitted compile is raised to, from 0 to 1000; see [Rank compiles for the OOM killer](#rank-compiles-for-the-oom-killer)                                                                                                                                                     |
| `journal_success_records`               | `summary`                                      | `each` turns the summaries off, though the store writer still groups results that finish together; see [Summarized success records](#summarized-success-records)                                                                                                                                      |

_Table 2: Supervisor configuration keys._

Every `cache_outcomes_*` retention key requires `cache_outcomes = "record"`;
validation rejects one written while recording is off.

Every retention value is a non-negative integer. A boolean, a string, a
fractional value or one outside the supported range is a configuration error
rather than a value to coerce: age is limited to 365,000 days, the byte and
record bounds to 2^63 - 1, the archive preset to 0 to 9, and the headroom to at
least one 12 MiB segment. Start-up fails with exit status 2 before any recorded
history is read, moved or deleted, so a mistyped policy never costs records.

Sockets live under `$XDG_RUNTIME_DIR/buildlimits`, falling back to
`/run/user/UID/buildlimits` when the variable is unset, because Unix socket
paths are limited to about 108 bytes.

`sccache_executable` and `kache_executable` may each be an absolute path or a
bare name. A bare `sccache_executable` stays in the composed vector and is
searched on the build's `PATH`; sccache's health probe runs no executable, so
nothing else resolves it. A bare `kache_executable` is resolved once on the
supervisor's own `PATH`, and the file it resolves to is the one both the health
probe and every composed group run. A supervisor started by systemd inherits a
minimal `PATH`, so configure an absolute path for a kache client installed
outside the usual directories.

```toml
slots = 4
cache_mode = "sccache"
cache_recovery = "manual"
cache_outcomes = "off"
```

### Rank compiles for the OOM killer

When a builder runs out of memory, the kernel's OOM killer should pick a
compile before it picks the supervisor or the managed cache server. Losing a
compile costs one retry; losing the control plane stalls every build.

The supervisor tries to raise each admitted compile's `oom_score_adj` to
`compiler_oom_score_adj` (default `800`) before the compiler starts. The
compiler and every process it forks inherit it. The control plane keeps the
score its own unit sets, normally 100, the user manager's floor, which makes a
ranked compile a more likely victim. This is a preference, not a guarantee. The
kernel also weighs how much memory each process uses, and a compile whose score
could not be raised runs at the score it inherits. The setting takes a whole
number from 0 to 1000. A negative score is refused at start-up because it would
rank a compile below the control plane and needs privilege. A score is only
ever raised, so a value at or below the score that a compile inherits changes
nothing for that compile. A compile that the supervisor launches inherits the
supervisor's score; one that the sccache server launches inherits the server's.
With `0`, a compile that the supervisor launches keeps any score of zero or
more that it inherits, and a negative one is still raised to zero. A compile
that the server launches for a cache miss is not ranked at all with `0`, and
keeps even a negative score.

This applies in every cache mode: `direct`, `kache`, and `sccache` for the
client the group runs and for any compile that runs there while the server is
down. A compile that the sccache server runs for a cache miss is the server's
child, not the group's, so the supervisor ranks it through the generated
compiler shim instead (see [Record cache outcomes](#record-cache-outcomes)).
The shim is used in `sccache` mode whether or not outcomes are recorded. This
is a change for hosts that never recorded outcomes: their compiler now runs
through a generated script. The earlier approximately 2 ms sample covered a
rustc query on another host, as recorded in ADR 014. A diagnostic sample on
30 December 2026 alternated 41 direct and 41 shim calls to a shell stub under
contention. Its median difference was 7.947 ms. Neither sample is a latency
bound. See [the migration guide](migrating-to-0.2.0.md) for the diagnostic
setup. Setup failures have one warning per reason for a compile the supervisor
cannot wrap. The shim raises the compile's score from
`BUILD_LIMITS_OOM_SCORE_ADJ`, passed by the supervisor, and leaves a cache hit
alone. The score is not part of sccache's cache key. Setting
`compiler_oom_score_adj = 0` installs no shim unless recording is on, which
restores the earlier behaviour; the launch child then keeps the score it
inherits, unless that is negative. See
[ADR 016](adrs/adr-0016-oom-rank-for-admitted-compiles.md).

If the supervisor cannot write the score, compiles run at the score they
inherit and the build is unaffected. The supervisor writes one journal line the
first time, naming the group and the reason, and no more. A cache-miss compile
that the shim cannot rank is reported once as well. If the supervisor cannot
prepare the report channel, it warns separately and retries on later requests.
A preallocated reserve signals refusal if the report write fails. A refusal can
still go unreported if both channels fail. The report is capped at 1 KiB and
read in 512-byte pieces; the reserve signals one refusal after report
saturation. Later refusals may go unreported once both bounded signals have
been consumed. The shim keeps warnings out of cached compiler output.

If compiler resolution or shim installation fails, the supervisor warns once
per reason and still uses sccache. A miss then inherits the server score, even
though the client runs at the requested score. Check the compiler path and
permissions on the runtime directory if this warning appears.

A supervisor warning looks like this:

<!-- tested-example: buildlimits-oom-rank-journal-line -->
```plaintext
group 7: cannot raise oom_score_adj to 800: Permission denied; compiles keep their inherited score (not logged again)
```

The journal line appears once, but every observed refusal is counted. The
supervisor writes an `oom_rank_failure` metric record for each observed one,
carrying the running count in `oom_rank_refusals` and the bounded
`oom_rank_reason`: `denied` (the kernel or container refuses the write), `gone`
(the compile exited before it could be ranked), `invalid` (the score file held
no number) or `other`. `build-limits-metrics` totals them as
`oom_rank_failure_count` and splits them by reason in `oom_rank_failures` under
`transitions`. A refused write from the cache-miss shim is not split by cause:
it is counted as `other`, including a permission refusal, and an unusable score
as `invalid`. A host that shows a steady `denied` count is running its compiles
at the inherited score.

The supervisor emits a metric at warning priority for the first observed
refusal and each hundredth refusal. The other metric records use info priority.
Use `journalctl -p warning` to see those count milestones. The separate shim
diagnostic line is written once per supervisor. Its warning budget is
independent of the metric priority.

The count covers only refusals the supervisor observes. Once the shim fills its
1 KiB report and uses the one reserved notification, later shim refusals can go
uncounted. Losing both reporting channels can also hide a refusal. Restarting
the supervisor resets the count and the reporting budget.

When a report cannot be read, the supervisor writes one warning beginning
`compiler ranking primary report cannot be read` or
`compiler ranking reserve report cannot be read`. It includes the bounded
category `missing`, `denied` or `other`. Admission and cache routing continue.
Repair access to the report directory if refusals must remain observable.
Surviving report channels are still read, and a later successful read is
counted. Losing both channels before observation can hide a refusal.

With outcome recording off, `shim_rank_fallback` still counts requests whose
ranking shim could not be installed or selected. It contains a closed
`shim_rank_reason` and the running `shim_rank_fallbacks` count. Report setup
and read faults produce `rank_report_failure`, with `rank_report_operation`
(`prepare`, `primary`, `reserve`), `rank_report_category` (`missing`, `denied`,
`other`) and `rank_report_failures`. Both events use info priority so repeated
faults do not flood warning output. Their operator warnings remain once-only.
These two events are written only with `journal_success_records = "each"`; by
default the `gauges` record carries the two totals instead. These counters
describe observations. They cannot reconstruct refusals lost after the report
and reserve are exhausted or unavailable.

#### What cache-miss ranking guarantees

Ranking is best effort. A build that runs unranked is better than a build
refused, so no ranking failure stops or fails a compile.

Guaranteed:

- the compile runs, whatever happens to ranking or its reporting;
- ranking never lowers a score that a compile inherited.

Not guaranteed:

- that a cache-miss compile is ranked. If the shim cannot be installed, the
  compile still runs, with the score it inherits from the cache server;
- that every refusal is seen. Losing both report channels may hide a refusal;
- that every refusal is counted. Saturating the report may cap the count.

So the absence of a warning does not show that a compile is ranked. To check,
read the score of each live compiler while a build runs:

<!-- tested-example: buildlimits-oom-rank-live-scores -->
```bash
for pid in $(pgrep -x rustc); do
  printf '%s %s\n' "$pid" "$(cat "/proc/$pid/oom_score_adj")"
done
```

A ranked compile shows `compiler_oom_score_adj` or higher. A lower value is a
compile that runs unranked.

### Record cache outcomes

Outcome recording is off by default. Set `cache_outcomes = "record"` only after
installing the recording-capable build and all journal readers that understand
its event vocabulary. Recording requires `cache_mode = "sccache"` and a
supported server version. This release supports sccache 0.14.0. It observes
completed cached requests; it never changes admission, cache composition or
compiler execution.

The local store is `$XDG_STATE_HOME/buildlimits/cache-outcomes.jsonl`, or
`~/.local/state/buildlimits/cache-outcomes.jsonl` when `XDG_STATE_HOME` is
unset. Its directory is private to the user (mode `0700`); the store and its
sibling `cache-outcomes.salt` use mode `0600`. The salt keys compile identity
digests. Stored values include a crate name and origin class, salted digests of
arguments and target, a bounded toolchain identity, the observed cache result,
and coarse runtime and parser-class fields. Raw compiler arguments, local
paths, environment values, request identifiers, source code and compiler output
are not stored.

The status command adds a `cache outcomes recording` line while recording is
enabled; once a reading or outcome has closed, that line also names the last
reason, which is the first thing to check when nothing is being attributed. If
an outcome was produced but could not become a store row, the line names how
many were omitted and splits them by the recorded cause: `without a key` when
the launch had no salted identity, and `without a label time` when no
wall-clock moment could date it. Those are the production signals for timing
evidence: nothing is dropped silently, and no attempt token, generation or path
appears in the line.

The same line reports two correlation counts about the rows the supervisor
_offered_ to the store writer: rows `offered without a correlation pair`, for
which the recorder could not establish an attempt identity, and rows
`offered repeating an attempt identity`, whose identity this process offered
more than once. A row the writer then refuses is counted separately in
`store_discarded`, so the two counts describe the offer, not a completed write.
Neither count names an attempt, a generation or a path.

Both counts are process-local: they describe what this supervisor offered since
it started, not the history the store holds. Rows already in the store never
increment them, and a restart begins both at zero. The repeat check remembers
only the most recent 4,096 identities, so an identity evicted from that index
is no longer detected as a repeat. If a matching row was stored and is included
in the selected snapshot, replay can inspect it.

The authoritative counts come from the replay, and they are printed with the
labels `duplicate attempts`, `conflicting attempts` and `uncorrelated labels` by
`build-limits-predict-dataset` and by the benchmark report
(`make predict-benchmark`). The dataset command reads the active store file
only by default, so a repeat split between an archived segment and the active
file is not counted there: pass `--history` to read the archived and sealed
segments as well, or `--all-salts` to read every salt domain in append order.
The benchmark does not extract a snapshot of its own: it reuses
`build/predict/history.jsonl` when that file already exists, so run
`make predict-dataset` first to refresh it before reading the report, or newer
offers will be missing from the comparison. A repeated attempt this process
counted may be an idempotent retry, a contradiction, or two rows from different
processes; only the replay can say which.

What each signal asks an operator to do:

- `without a key` — the recorder could not build the salted cache identity.
  Check that the store salt is available. These counts only ever grow, and a
  restart begins them at zero, so recovery shows as the count no longer
  increasing while outcomes keep arriving.
- `without a label time` — no wall-clock moment could date the reading. Check
  the system clock and the statistics query; a sustained count means labels are
  being observed but cannot be placed in time.
- `offered without a correlation pair` — the recorder offered a row with no
  correlation evidence. The counter checks for an attempt and a supervisor
  generation together, not for a single attributable launch: a row states no
  group when its launch payload carries no supervisor generation, which the
  current shell always supplies, so a sustained count means the correlation
  evidence is not reaching the recorder. The count resets when the supervisor
  restarts.
- `offered repeating an attempt identity` — this process offered one attempt
  twice. That is expected after a retried append, and it also resets on
  restart. Read the replay report's duplicate and conflict counts before
  treating it as a fault.
- `cache outcome recorder disabled during initialization` — construction
  failed, so recording is off until the supervisor restarts. The last reason is
  kept for the next status read. If recording stops after an internal failure,
  the line reports that and keeps the last reason when one was recorded. If a
  single status read cannot build the outcome snapshot, the line reads
  `cache outcomes status unavailable`; recording continues and a later read may
  recover, so this is not a recorder failure. For history and reading or store
  failures, query:

```bash
build-limits-metrics --since 1d --max-records 100000
build-limits-cache-replay h3
build-limits-cache-replay h2
```

### Per-request cache labels on busy hosts

On a host that is always building, the counter window never finds a quiet
point, so most outcomes used to arrive as `unattributed` with
`window_overflow`. With `cache_outcomes = "record"` and
`cache_mode = "sccache"` the supervisor now labels each cached request from its
own evidence instead
([ADR 014](adrs/adr-0014-per-request-cache-outcome-labels.md)):

- `build-limits-rustc` resolves a rustup proxy to the concrete toolchain
  `rustc` before admission, using the request's own environment and directory.
  Resolution costs one `rustc --print sysroot` call (about 31 ms) per request
  that goes through a proxy; a concrete compiler costs nothing.
- The supervisor runs sccache over a small generated shell script (a shim) in
  place of that `rustc`. sccache calls the compiler for hashing probes on every
  request and for a real compile only on a miss, so the shim reports exactly
  what sccache did. The cache key is unchanged and there is no cold start.
- A request that exits successfully after probes only is a `hit`. One whose
  compile ran in the cache server's scope is a `miss`; one whose compile ran in
  the request's own scope, because sccache could not cache it or lost the
  server mid-build, is `not_cached`. One that exits non-zero is `failed`; one
  whose command line sccache cannot cache is `declined` or `not_compile`. If
  the shim reports nothing, or its last record was cut short or its compile
  record could not be written, the row is `unattributed` with
  `shim_unreported`; if the group's exit was not observed, `exit_unknown`.
  Shim-labelled rows carry the attribution `request`. Counter-window hits and
  misses carry `solo` or `unanimous`.
- When a request cannot be wrapped (for example `+toolchain` arguments, or a
  compiler that is not `rustc`), it falls back to the counter window for that
  request. The status line counts these as `window fallbacks`, by reason; see
  [Why a request fell back](#why-a-request-fell-back).

The status line reports `N labelled of M outcomes`, and the metrics report's
`cache_outcomes` section carries `labelled` and `label_rate` beside the reason
distribution. Shims live under `$XDG_RUNTIME_DIR/buildlimits/shims`, and each
live group has one marker file under `.../markers`; the supervisor deletes a
marker when the group ends and clears any left behind at start-up. Enabling
this needs only a new build-limits release: no sccache restart and no sccache
logging changes. The store moves to format version 6; version 5 history stays
readable. Before the first version 6 row, a restart seals an older active file
in segmented mode and rewrites it in place in unsegmented mode. In segmented
mode, a file within the segment size whose rows have expired is compacted
instead, and an oversized file is sealed even then.

### Why a request fell back

The status line's `window fallbacks` clause counts launches that were left to
the counter window, by a closed reason. None of them fails a build.

| Reason                   | Meaning                                                            |
| ------------------------ | ------------------------------------------------------------------ |
| `compiler_unsupported`   | The compiler is not `rustc`, such as `clippy-driver`               |
| `compiler_unresolved`    | The supervisor could not find the compiler the request names       |
| `no_compiler`            | The adapter found no compiler to run                               |
| `toolchain_argument`     | The request names a `+toolchain`, which is not resolved            |
| `proxy_unanswered`       | A rustup proxy did not answer `--print sysroot` in time, or at all |
| `proxy_answer_unusable`  | The proxy named a toolchain without a usable `rustc`               |
| `proxy_check_failed`     | The file system could not say whether the compiler is a proxy      |
| `compiler_lookup_failed` | The file system could not say whether the compiler file exists     |
| `shim_not_concrete`      | The compiler is not an absolute path to an executable file         |
| `shim_is_proxy`          | The compiler is a rustup proxy, which sccache would bypass         |
| `shim_install_failed`    | The shim could not be written under the runtime directory          |
| `shim_untrusted`         | A shim already there does not match the one this release writes    |

_Table: Fallback reasons._

The counts are cumulative since the supervisor started and appear only in the
status output. The metrics report is built from journal events, which do not
carry them.

The metrics report's `cache_outcomes` section groups observed outcomes and
attribution, reading failures and skipped readings, store operations, child
sightings and sampling failures. H2 and H3 replay read the local store only. H3
compares the parser prediction with attributed outcomes and refusal summaries.
H2 combines full-emit child sightings with prior hit runtimes for the same
compile key. The runtime clue compares each row with the median of the key's
most recent 64 earlier hits, on every replay path, so a key built thousands of
times cannot make replay memory grow with the history. That window is a
deliberate classifier change from earlier releases: a history whose key has
more than 64 earlier hits can produce a different runtime and combined
agreement figure, and so a different H2 verdict, although every reported field
and the report schema are unchanged. H2 evaluates only sampled keys that have
both a hit and a miss, and requires 100 evaluable rows and 2,000 attributed
outcomes. H2 reports `supported` at 95% agreement, `refuted` below 90%, and
`inconclusive` between those thresholds. Both commands print the time span the
store covers and the limits of their sample: labels come from shim evidence,
solo windows and unanimous windows, so a verdict may not represent busy, mixed
traffic, and H2 also states that child sightings are sampled, which biases the
sighting clue towards long misses.

While cached requests are moving, the supervisor samples the managed server's
control group every 250 ms and inspects at most 64 processes per sample. It
matches full-emit children to active requests by `-C metadata` in memory. The
store keeps only a sighting token and sample count; it never stores arguments
or metadata values. If active requests share metadata, the sighting is
`ambiguous` and contributes no child-only H2 evidence. `not_seen` records mean
that at least one sample found no matching child; short compiler processes may
finish between samples.

This is evidence collection, not a hit prediction shown to users or used by the
supervisor.

To reset the history completely, stop the supervisor and delete
`cache-outcomes.jsonl`, `cache-outcomes.jsonl.bad` and `cache-outcomes.salt`,
then start it again. This loses replay history, including any `.bad` backup
kept from a corrupt store, and creates a new salt, so future keys no longer
join to the deleted store. A corrupt or version-mismatched store is moved to
`.bad` at recording startup, but only when that backup does not already exist;
otherwise recording remains unavailable. Read-only replay leaves the store
untouched and reports the decoding failure.

For an upgrade, install every journal reader first, then the supervisor build
while recording remains off. Set `cache_outcomes = "record"` only after that
build is active. To downgrade, set the option to `off` and restart gracefully;
remove the key before downgrading to a build that predates this setting. When a
new sccache version produces `unsupported_version`, add the version and its
fixtures to `SUPPORTED_SCCACHE_VERSIONS` in the recorder as one change and run
`make test-sccache-host` against it. The host check runs for every supported
version instead of skipping, so merge that change only once the check passes.

If the opt-in real-binary check cannot run, follow
[ADR 005's private real-binary fallback procedure](adrs/adr-0005-cache-outcome-recording.md#d9-keep-the-real-binary-check-private-and-non-blocking).
Build the same small crate once cold and once warm through the normal admitted
supervisor, then compare adjacent sccache statistics windows. Do not bypass
admission with a private compile. The recorder writes final outcome labels and
keeps no provisional marker, so a fallback run produces no confirmed H2 or H3
evidence; treat what it observes as unconfirmed.
[ADR 005's counter confirmation rule](adrs/adr-0005-cache-outcome-recording.md#d12-confirm-provisional-labels-only-if-needed)
applies only if a trailing counter is demonstrated, and this release does not
demonstrate one.

### Archive cache-outcome history

The supervisor writes outcomes into the active store; it never compresses
history. A separate timer-facing command, `build-limits-outcome-archive`, moves
closed history into verified XZ archives and applies the configured retention
policy. It runs outside the supervisor, so archiving cannot delay admission or
token accounting.

Run it from a systemd user timer as the same user that runs the supervisor. A
oneshot service and a daily timer are enough:

<!-- tested-example: buildlimits-outcome-archive-service -->
```ini
# ~/.config/systemd/user/buildlimits-outcome-archive.service
[Unit]
Description=Archive closed buildlimits cache-outcome history

[Service]
Type=oneshot
ExecStart=%h/.local/bin/build-limits-outcome-archive run
MemoryMax=512M
TimeoutStartSec=2h
```

<!-- tested-example: buildlimits-outcome-archive-timer -->
```ini
# ~/.config/systemd/user/buildlimits-outcome-archive.timer
[Unit]
Description=Daily buildlimits cache-outcome archive

[Timer]
OnCalendar=daily
Persistent=true

[Install]
WantedBy=timers.target
```

Enable the timer with:

<!-- tested-example: buildlimits-outcome-archive-enable -->
```bash
systemctl --user enable --now buildlimits-outcome-archive.timer
```

`Persistent=true` makes the timer run once at the next start after a missed
firing, so a host that was off still archives its closed history. If
`uv tool install` placed the command elsewhere, use that absolute path: a user
unit does not read your shell's `PATH`. A second run that starts while one is
in progress exits with status 75 rather than waiting or racing.

A user unit also does not read your shell's environment, so the command falls
back to the same defaults the supervisor uses: `--config` resolves to
`~/.config/buildlimits/supervisor.toml`, and `%h` in `ExecStart` expands to
your home directory. If the supervisor reads a different configuration file,
pass `--config` with its absolute path in the unit; the retention keys come
from that file, never from the unit's environment.

The store path has the same caveat. The user manager resolves `XDG_STATE_HOME`
from its own environment, which normally holds the value it was started with
rather than the one in your current shell, so the timer can look in a different
directory from the supervisor. If the supervisor writes under another
`XDG_STATE_HOME`, pass `--store` with the store's absolute path in the unit. A
unit that sets neither archives whatever the default resolves to, and an empty
run is still a success, so check `last-run.json` in the archive directory after
the first firing.

Use `inspect` to see what a run would do without changing a file or a
directory's mode, or `run --dry-run` to take no lock and write no state. Both
still validate the store's directories, so a symlinked or shared component is
refused exactly as a run would refuse it. `run` performs the plan under its own
lock:

<!-- tested-example: buildlimits-outcome-archive-commands -->
```bash
build-limits-outcome-archive inspect
build-limits-outcome-archive run --dry-run
build-limits-outcome-archive run
```

All three accept `--store PATH`, `--config PATH` and `--json`. `--config`
defaults to `~/.config/buildlimits/supervisor.toml`, the file the supervisor
uses, so the command reads the same retention keys. `--store` names the active
store file; without it, the default is the one described under
[Record cache outcomes](#record-cache-outcomes). The plain output is a bounded
set of status lines; `--json` prints the same report as one stable document
with sorted keys. Neither form prints a filesystem path on a successful run.
The one exception is an unreadable configuration file, which is reported on
standard error before any report exists and does name the file.

Every plain report also names when the firing started and how long it took, so
a journal reader can tell a slow run from a stalled one:

```text
started: 2026-11-19T17:30:00Z
elapsed: 1.250s
```

Both figures come from the report's own clock readings, so `elapsed` is the
span the report describes rather than the time the reader happens to run it.
The JSON form carries the same times as `started_at` and `finished_at`.

A reading that has to be retried writes one bounded line per attempt to
standard error, such as `retry: snapshot attempt 2 reason inventory_changed`.
The line names the operation, the attempt and a closed reason, never a path, so
a store the writer keeps changing is visible in the timer's journal.

Each firing also publishes one `archive_run` metric record: its status and
reason, the archived, trimmed, deleted and quarantined action counts, the
closed eviction cause each trim or deletion served, the retained logical bytes,
row count and unmeasured entries, the number of failed sequences, and the
elapsed seconds. Records go to the native journal only when systemd started the
command, because a shell session has no journal stream to address; they never
include a path.

The plain report's `retained:` line gives the logical bytes against the budget,
and its `history:` line gives the rows the store retains, the observed span
they cover and, when any segment's metadata is missing, how many entries could
not be measured:

```text
history: 1240 records, observed 2026-11-01T08:00:00+00:00..2026-11-19T17:30:00+00:00
history: 1240 records, 2 unmeasured, observed 2026-11-01T08:00:00+00:00..2026-11-19T17:30:00+00:00
```

An inspection or dry run reports the bytes the store still holds, not the
estimate after the eviction it plans; the JSON plan carries that post-eviction
estimate as its own `retained_logical_bytes`.

When an archive's sidecar is missing or cannot be trusted, its logical size is
unknown and the report uses its compressed file size instead. The plain report
then adds a `retained fallback:` line and the JSON carries
`retained_fallback_bytes`, so the total is never mistaken for a fully measured
logical count.

The count covers the closed rows that segment metadata describes and every row
still in the active file, including rows the age rule has already expired and
the writer has not yet compacted. Those rows are not retained history, so the
budgets described below do not count them; the report describes what the store
physically holds until the writer's next compaction. An unmeasured entry, such
as an archive whose sidecar was lost or a file that cannot be decoded,
contributes no rows and no span, so a report never presents an unknown part of
the history as empty. An archive is refused as corrupt when its final row is
torn: publication always terminates an archive, so a fragment at the end means
the file is not the archive a run published, and counting it would overstate
retained history. The JSON carries the same figures as `retained_records`,
`observed_from`, `observed_until` and `unmeasured_entries`.

The writer seals the active file when an append would take it past 12 MiB, so
no single source the archiver or a retention pass streams through exceeds that
bound.

### Enforce retention without archiving

Archiving closed history is optional. The same command's `retain` subcommand
applies the configured retention policy to active and closed history without
archiving a sealed source. Use it when a host should enforce the age, byte and
record bounds but should not spend CPU compressing history that has not been
archived yet, or when a separate archive timer already handles compression. An
existing archive is still recompressed when it straddles a bound, because
keeping published history compressed is part of the contract.

`retain` shares everything that decides an outcome with `run`: the validated
policy, the archive lock, the settled inventory-and-active reading, the
retention floor, the oldest-first eviction order and the exit codes. It never
schedules archival. A sealed source that straddles a bound is rewritten in
place. A sealed source is removed whole when an applicable bound takes all of
its rows — every row older than the age cutoff, for instance, even when the
byte and record budgets are unmet. An existing XZ archive is recompressed or
removed whole and is never converted back to plain.

An in-place rewrite streams the source one row at a time into a verified
private temporary beside it, then publishes in a fixed order: a durable
`segment-NNNNNNNNNNNN.jsonl.trimming` marker, the atomic rename, the new
metadata, and finally the marker's removal. While the marker exists the
inventory treats the source's counts, span and salt as unknown, so a process
that stops anywhere in that sequence leaves work the next firing repairs from
the file itself rather than metadata that may describe bytes already replaced.
The metadata keeps the source's original seal time, so a rewrite does not make
the history look younger. If that metadata cannot be read, the rewrite records
its own moment instead: the original seal time cannot be recovered from another
verified source. A host with an aborted rewrite reports it on its own line:

<!-- tested-example: buildlimits-outcome-retain-unfinished-trim -->
```text
unfinished sealed trim: 3
```

Retention records each removal in the same atomic step that performs it: the
segment's own file is renamed to `segment-NNNNNNNNNNNN.jsonl.removed` in
`cache-outcomes.archive/`, so the live name disappears exactly when the record
appears. The record is then truncated, because its existence is the evidence,
and it stays until the retention floor covers it. A record can remain after an
interruption that stopped between the rename and the floor write; it is the
evidence the next firing reads, and it is retired once the floor covers it. A
removal whose rename fails leaves the segment where it was and publishes no
record, so a later loss of that sequence is reported as a gap rather than read
as an intentional removal: a record can never describe a sequence the store
still holds. A record found beside a sequence the store still holds therefore
stops the run with `reason: unreadable` for an operator to inspect. Do not
remove these files by hand.

The operation needs temporary disk space beside the sealed directory for the
temporary it writes, so `cache_outcomes_archive_headroom_bytes` covers both
operations. The pass refuses to start when the filesystem cannot hold one
segment, and a filesystem that fills while it works reports `no_headroom` at
exit 75 so the timer retries.

Schedule it as its own oneshot service and daily timer, as the same user that
runs the supervisor. A firing that only rewrites sealed history holds no
encoder, but one that trims an existing archive recompresses it with the same
encoder the archive command uses. The unit below therefore allows the same
memory as the archive command's; a host whose closed history is entirely sealed
may lower `MemoryMax`, while one that keeps archives should not.

<!-- tested-example: buildlimits-outcome-retain-service -->
```ini
# ~/.config/systemd/user/buildlimits-outcome-retain.service
[Unit]
Description=Enforce buildlimits cache-outcome retention

[Service]
Type=oneshot
ExecStart=%h/.local/bin/build-limits-outcome-archive retain
MemoryMax=512M
TimeoutStartSec=1h
```

<!-- tested-example: buildlimits-outcome-retain-timer -->
```ini
# ~/.config/systemd/user/buildlimits-outcome-retain.timer
[Unit]
Description=Daily buildlimits cache-outcome retention

[Timer]
OnCalendar=daily
Persistent=true

[Install]
WantedBy=timers.target
```

Enable the timer with:

<!-- tested-example: buildlimits-outcome-retain-enable -->
```bash
systemctl --user enable --now buildlimits-outcome-retain.timer
```

The configuration and store caveats are the same as for the archive command:
pass `--config` and `--store` when the supervisor reads or writes somewhere
other than the user manager's defaults. Both timers may run side by side,
because they take the same non-blocking lock; a firing that finds it held exits
75 and leaves the work to the next one. Running both is safe but redundant:
`run` already applies retention after archiving.

The first command below is a preview: it takes no lock, changes no file and
records no report, so it is safe to run at any time. The second applies the
configured retention bounds and does change files. Copy only the first command
to preview a firing:

<!-- tested-example: buildlimits-outcome-retain-commands -->
```bash
build-limits-outcome-archive retain --dry-run
build-limits-outcome-archive retain
```

The plain report labels the operation and what it does not do:

<!-- tested-example: buildlimits-outcome-retain-report -->
```text
operation: retain
status: ok
retain: sealed history is rewritten in place, never compressed
```

Its `actions`, `evictions`, `limits` and `history` lines carry the same
meanings as for an archive run, and `--json` publishes the same document with
`"operation": "retain"`. A retention firing writes `last-retain.json` beside
the archives and leaves `last-run.json` untouched, so reading one operation's
latest result never hides the other's. It publishes one `retention_run` metric
record with the same fields as `archive_run`, and its archived count is a
measured zero.

A wall-clock jump of more than a day between two firings is treated as suspect,
exactly as the writer treats one inside a process. Each locked firing records
`clock-baseline.json` with the boot identifier, the wall time and
`CLOCK_BOOTTIME`; the next firing compares its own reading with it. When the
two clocks disagree by more than a day, that firing withholds the age bound,
still applies the byte and record bounds, and reports:

<!-- tested-example: buildlimits-outcome-retain-clock-skew -->
```text
clock skew: age eviction withheld
```

The plain `cutoff:` line then reads `withheld by clock skew` rather than
claiming age eviction is disabled, and the JSON carries `"clock_skew": true`.
The firing records its own reading, so the next undisturbed firing applies the
real age bound. A reboot, a missing baseline or a damaged one applies no guard,
because a fresh boot and a fresh store have nothing to compare. A recorded
baseline that lacks a boot identity or a boot time is reported separately:
`clock_boot_state` names a boot-clock source that is `unavailable` or
`unreadable`, and `clock_comparison` is `not_comparable` when the pair lacks a
field the comparison needs. The plain report then prints
`boot clock: unavailable; no guard was applied` or
`clock comparison: not comparable; no guard was applied`; no age guard applies
in either case, and the capacity bounds still do. `inspect` and `--dry-run`
report the decision without acting on it and never replace the baseline, so a
preview shows the age eviction a real run would perform on a quiet clock.

Retention is one policy shared by the writer, the archiver and the read-only
history view. Whichever bound is reached first evicts the oldest history:

- Age is counted from each row's observation time. A row whose observation
  time equals the cutoff is retained; one older than the cutoff is not.
- The byte budget counts logical uncompressed bytes across active, sealed and
  archived history. The header row and every row's terminating newline are
  included, and an archive contributes its sidecar's `logical_bytes`, so
  compression never moves the boundary. The archives' physical XZ size is
  reported beside that figure but is not compared with the budget. The active
  file contributes only the bytes of the rows the age rule keeps, because a row
  the writer will compact away is not retained history; counting it would evict
  closed history to make room for bytes retention has already released. When
  the active file cannot be decoded, its committed bytes are unknown, so the
  byte budget is deferred rather than decided from the whole file, whether or
  not an age cutoff applies: the whole file includes any append the writer has
  not committed and may roll back. The run reports `unsettled` and exits 75,
  and the next firing retries.
- Eviction is oldest-first. A record whose observation time equals the age
  cutoff is retained; one older than the cutoff is not. For the byte and record
  bounds, oldest means earliest in append order: the active file and each
  archive are logs, so the leading rows are the ones the writer received first.
  Clock movement can make append order and observation order disagree; only the
  age bound reads observation time.

A single firing may apply retention over more than one pass. The byte and
record walks act on the rows that survive the age rule, so while an age trim is
still pending the run plans no whole deletion and no byte or record trim; it
applies the age trim first and re-plans from the measured history. The same
applies after a duplicated source is reconciled, while an archive's sidecar is
missing or corrupt, and while a sealed source has no writer metadata: none of
them is measured well enough to choose a whole deletion or a trim. A walk that
reaches an entry it cannot yet rewrite, such as a sealed source larger than the
remaining allowance, also stops there and leaves the rest of the budget to the
follow-up pass. The writer does not take the archive lock, so it can also seal
a source after the run has planned. Each follow-up pass re-reads the store and
archives what it finds before applying the budget, so a source that arrives
mid-run is still measured and capped in the same firing. A pass that
quarantines a damaged archive or sealed source stops before eviction, because
the rows it removed were part of the total the budget was planned over; the
next firing decides retention from what remains, and the run still reports the
corruption at exit 3. The passes are bounded: if new seals keep arriving and
work remains, the run reports `status: unsettled` and exits 75, and the next
timer firing continues. The final report is read the same way: the inventory is
scanned on both sides of the active-file read and the reading is retried when
they disagree, so a seal cannot leave either copy out of the count. A writer
that seals on every reading leaves the report unsettled too, rather than
recording one partial reading as the run's result. The final report also
re-plans retention from that reading: when the writer appends or seals past a
bound after the last retention pass, the run reports `unsettled` at exit 75
rather than telling the timer the store is within its bounds while the next
firing still has to evict. `inspect` and `run --dry-run` plan and report from
that same settled reading, so the plan and its figures describe one version of
the store; a store that never holds still makes them report `unsettled` with no
plan and exit 75. The report's `active_bytes` comes from the reading its row
count came from.

A plan that leaves a configured budget to a later pass reports
`retention: deferred` on its plain output and `"retention_deferred": true` under
`plan` in JSON. Its `trim` and `delete` counts describe only what the first
plan could decide, so `inspect` and `run --dry-run` cannot be read as the run's
final eviction; the run's `actions` list records what it performed.

The writer also enforces the age bound when it starts, and on every append: an
active file whose oldest record predates the cutoff, and which is not also
oversized, is compacted as the store loads, and a row that arrives already
expired is dropped once it is appended. A host that was idle past the bound, or
one that only receives old observations, therefore does not carry its expired
rows forward indefinitely. An oversized file is sealed first, and the
archiver's next run applies the age policy to that segment; a retention-only
firing trims the sealed source in place without archiving it.

Temporary disk use is separate from the budget. Each sealed segment is
compressed and verified whole before any eviction, and a trim needs room for
the archive it is rewriting, so `cache_outcomes_archive_headroom_bytes` is a
floor on free space beside the archive directory rather than part of the
retained total. Retained bytes can exceed the budget between runs by the
history sealed since the last one. The run replans after archiving, so one
successful run brings closed history within the budget unless a failure stops
it. The archiver evicts closed history only and never rewrites the active file,
so when the active file alone is over the budget the retained total stays above
it until the writer next compacts or seals. A running writer keeps the policy
it loaded at start, so a reduced bound reaches it at the next supervisor start.

A changed bound takes effect where its owner next acts. A running supervisor
keeps the policy it loaded when it started, so clean shutdown applies the
bounds it started with rather than any edited ones. Reducing the byte, age or
record bound therefore compacts or seals the active file at the next supervisor
start, and evicts closed history at the next archive or retention run. A
reduced record cap seals a segmented active file so the archiver can trim the
closed rows; a byte or age bound compacts it in place. No running process
rewrites history merely because the configuration changed.

A wall-clock jump of more than a day, in either direction, is treated as
suspect. The writer then skips age eviction for that pass, reports `clock_skew`
rather than `expired`, and still applies the byte and record bounds; the next
undisturbed pass applies the real age bound. Future-dated rows stay until the
clock agrees with them, so moving the clock back does not expire them by age;
the byte and record bounds still apply.

The retention keys and their defaults are in [Table 2](#supervisor-settings).
The 12 MiB default is the legacy bound, so a host that writes none of the keys
keeps its current store shape. Set `cache_outcomes_max_bytes` to a larger
logical budget to retain more history; a budget larger than one 12 MiB segment,
or `0`, switches the store to segmentation so the active file stays bounded.
Every retention key requires `cache_outcomes = "record"`.

To retain up to 30 days or 15,000,000,000 logical bytes, whichever is reached
first, with no hidden row cap:

<!-- tested-example: buildlimits-cache-outcomes-retention -->
```toml
cache_outcomes = "record"
cache_outcomes_max_age_days = 30
cache_outcomes_max_bytes = 15000000000
cache_outcomes_max_records = 0
cache_outcomes_archive_headroom_bytes = 25165824
```

The same text can be written by an Ansible `copy` or `template` task for
`~/.config/buildlimits/supervisor.toml`; the supervisor needs no other change
to honour it.

Configure the retention keys before enabling the archive timer. The archiver
applies the same policy from the same file, so a timer enabled while the file
still holds the legacy 12 MiB default evicts archived history down to that
budget. A deployment that writes none of the keys keeps its pre-timer
behaviour: one active document, in-place compaction, the 10,000-row cap and no
archived history. Adding a larger `cache_outcomes_max_bytes` moves the existing
store into segmented mode at the next start, without rewriting the history
already on disk.

The 15,000,000,000-byte budget this design targets is not the default. Write
`cache_outcomes_max_bytes = 15000000000` in `supervisor.toml` before enabling
the timer, or the run retains only the legacy 12 MiB. Provisioning that key,
and the timer itself, on a managed host is outside this release; configure them
on the host that runs the archiver.

The writer and archiver keep their state beside the store:

- `cache-outcomes.seq` is the writer's next-sequence counter.
- `cache-outcomes.sealed/` holds closed plain segments,
  `segment-NNNNNNNNNNNN.jsonl`, with `segment-NNNNNNNNNNNN.jsonl.meta.json`
  sidecars. A `segment-NNNNNNNNNNNN.jsonl.trimming` marker records an in-place
  rewrite that has not yet published its metadata, and `.retain-*.tmp` files
  are the temporaries such a rewrite leaves if it stops.
- `cache-outcomes.archive/` holds `segment-NNNNNNNNNNNN.jsonl.xz` archives
  with `.jsonl.xz.json` sidecars, plus `retention.json`,
  `retention-pending.json`, `last-run.json`, `last-retain.json`,
  `clock-baseline.json`, `archive.lock` and `quarantine/`. It also holds the
  removal records `segment-NNNNNNNNNNNN.jsonl.removed`: removing a sequence
  renames its own file to this record in one atomic step, and the record is
  cleared once the floor explains the deletion.

The archiver refuses a store whose directories, or any directory above them,
are symlinks, are not directories, or are writable by another user; such a run
exits 1 with `reason: unreadable` and prints no path. The sealed and archive
directories must also share one filesystem, because removing a sealed source
publishes its record by renaming the source into the archive directory; a split
store exits 1 with `reason: unreadable` before any work. Keep the store in a
real, private directory tree. A root-owned directory with the sticky bit set,
such as `/tmp`, is accepted as an ancestor, but the store's own directories
must be private and owned by the account that runs the archiver. The active
file is inspected the same way: only an absent file counts as empty history. A
path that exists but is not a regular file, or one that cannot be inspected,
ends the run at exit 1 with `reason: unreadable` instead of being counted as an
empty store. A run with a record cap also exits 1 when the active file's rows
cannot be decoded, because it cannot show that the store is within the cap.

An archive preserves the source segment's record schema and the salt
identifier, so decompressing one yields the segment's JSON Lines content byte
for byte apart from a repaired torn tail. A segment written by the current
release therefore archives its version 3 fields unchanged, while a segment that
still holds version 1 or 2 rows archives those rows unchanged; readers must
accept all three, and a reader of an earlier version cannot read every archive.
Archived records keep the same privacy boundary as the active store: they
contain the same redacted fields and no raw arguments, paths or compiler output.

`build-limits-cache-replay` and `build-limits-predict-dataset` can read the
whole retained history. `--history` reads archived, sealed and active history
for the newest salt domain; `--salt-id ID` reads one named domain; and
`--all-salts` reads every domain in append order. Both `--salt-id` and
`--all-salts` imply `--history`. With none of these flags, each command reads
only the active store, exactly the rows an existing invocation read before. A
history read returns the same committed rows as that active-store read: a final
row whose newline has not been written is the writer's append in flight, and it
is left out however the history is read. That is a statement about the input,
not about the H2 classifier: the runtime window described above applies to
every replay path.

A report read across domains names every salt it counted, so a figure that
spans a salt change is never attributed to the newest domain alone. The list is
bounded: at most three identifiers are printed before it says that more exist,
so a damaged store cannot make the provenance line unbounded.

To reset history completely, stop the supervisor before removing the store.
Deleting only `cache-outcomes.jsonl` no longer clears retained history once
segments exist: also remove `cache-outcomes.seq`, `cache-outcomes.sealed/` and
`cache-outcomes.archive/`, together with the salt and `.bad` files described
above.

The command maps every outcome to a closed exit status a timer can act on:

- `0`: success.
- `1`: an operational failure, such as an unreadable store or archive
  directory.
- `2`: usage or invalid configuration. This is the only case that can print a
  local path, on standard error.
- `3`: corruption that needs an operator, such as a segment that cannot be
  decoded, a damaged archive, or a sidecar that cannot be repaired.
- `75`: a temporary condition, such as another run holding the lock,
  insufficient temporary headroom, or history whose retention or report could
  not be settled from a stable reading because the writer kept changing the
  store. The next timer firing should retry.

### Size the archive timer unit

`make outcome-archive-bench` measures one segment and prints its sizes, the
elapsed time, the peak resident memory and the scratch disk the pass used. Set
`SEGMENT=/path/to/segment.jsonl` to measure a real segment instead of a
generated one. At the default preset, on the development host:

| Source                   | Records | Archive | Elapsed | Peak RSS | Scratch |
| ------------------------ | ------- | ------- | ------- | -------- | ------- |
| 6.4 MiB recorded history | 10,296  | 538 KB  | 0.9 s   | 124 MB   | 538 KB  |
| 12 MiB                   | 62,830  | 746 KB  | 3.5 s   | 140 MB   | 746 KB  |
| 100 MiB                  | 523,588 | 6.2 MB  | 33 s    | 143 MB   | 6.2 MB  |

The first row measures a store this host actually recorded, not a generated
one: 10,296 rows at 655 bytes each, which is within one per cent of the 661
bytes per record that issue #63 measured on Rohga, so it is the closest
available stand-in for that host's history. Its archive is 8.0% of the source,
against 6% for the generated segments, so a generated input understates the
archive a real backlog leaves behind; the elapsed figures are not comparable
across the two, because the recorded row is a sixth of the smallest generated
segment and the fixed cost of a pass weighs more on it.

The peak does not follow the segment: eight times the rows moved the peak
resident set by 3 MB. What dominates it is the compressor's dictionary, which
the report also gives as a traced peak of about 98 MB; that figure tracks the
XZ preset, not the history. Compare `peak_rss_bytes` with a unit's limit, and
leave headroom for the interpreter: `MemoryMax=512M` is ample for preset 6. Run
the benchmark as a plain command to get the traced peak. A process that is
already tracing, such as one started with `PYTHONTRACEMALLOC=1`, keeps its own
peak and the report states `peak_python_bytes` as zero rather than discarding
or misattributing that peak.

Throughput is about 3 MB/s of logical input, so a first run over a 15 GB
backlog takes roughly 80 minutes, while a daily run over one day's segments
takes seconds. Set `TimeoutStartSec` to cover the backlog rather than the
steady state, for example `TimeoutStartSec=2h`. Scratch use is bounded by the
archive the pass writes. The `cache_outcomes_archive_headroom_bytes` setting
requires that much free space when a run starts; it is a check, not a
reservation, so another writer that fills the filesystem after the check still
stops the pass. A run that meets a full filesystem reports the retryable
status: nothing is corrupted, and the next timer firing picks the work up once
space returns.

### Read the retention diagnostics

Three surfaces answer the same two questions separately: what policy is in
force, and what history it currently retains.

- `build-limits-status` adds a `cache outcomes retention` line while recording
  is enabled. It names the effective age, byte and record bounds and the active
  file's row and logical-byte count; an incomplete read says so rather than
  showing a partial count as exact, and a complete read's count and byte total
  describe the same state. A snapshot reports `repair_pending` when a refused
  append left a fragment the writer has not yet compacted away, so the size it
  measures covers bytes no row accounts for. Its JSON form carries the same
  `limits` and `active` documents.
- `retention.json` records the retention floor, the retained logical bytes,
  the budget, the cutoff, and the `limits` and `retained` documents. The floor
  advances only across a contiguous run of deletions from its recorded value,
  so an archive removed beyond a sequence that is already missing does not
  excuse that missing sequence: it keeps being reported as a gap. With no
  recorded floor, the walk starts at the lowest sequence the run can account
  for, counting both surviving history and the archives it deleted itself, so a
  lost record does not hide a hole below this run's own deletions. A run that
  cannot replace this file writes its floor to `retention-pending.json`
  instead; every later read merges the two records and uses the higher valid
  floor, so a fault local to one file does not turn a completed deletion into a
  reported gap. A removal counts as completed once the archive itself is
  confirmed gone: a sidecar cleanup or directory sync that fails afterwards is
  still reported as a failure, but the deletion advances the floor rather than
  leaving the sequence to be reported as lost history. A lookup that fails for
  any other reason, such as an archive the process may no longer inspect,
  proves neither outcome, so the failure is reported without advancing the
  floor.
- `last-run.json` is the full report of the most recent archive firing that
  installed its state, and `last-retain.json` is the same for the most recent
  retention-only firing. They are the latest _persisted_ reports, not a log of
  every firing: a run that could not install its state leaves the previous
  document in place, so check the command's output or the journal for a failure
  that was never persisted. Each has the shape the `--json` form prints,
  including its `operation` key, and neither replaces the other.
  `clock-baseline.json` records the boot identifier, wall time and
  `CLOCK_BOOTTIME` of the most recent locked firing, which the clock guard
  compares the next firing with. A record this code did not write, including
  one larger than its read bound, is damaged and applies no guard.

`limits` describes the policy: `max_age_days`, `max_age_seconds`, `max_bytes`,
`max_records` (`null` when count is unbounded), `headroom_bytes`,
`segment_bytes`, `segmented`, `age_eviction` and `byte_eviction`. A zero age or
byte bound is reported as `0` with its `*_eviction` flag `false`, so "disabled"
is never mistaken for "retain nothing".

`retained` describes the history those bounds produced: total `record_count` and
`logical_bytes`, the split across `active_bytes`, `sealed_bytes`,
`archived_logical_bytes` and `archived_physical_bytes`, `closed_segments`,
`active_records`, the first and last observation times, the `span_seconds`
between them, and `complete`. `complete` is `false` when a closed segment's
metadata is missing, the active file could not be read, or the writer replaced
the active file while the run or an inspection was measuring it. The counts are
then not exact: an unmeasured entry leaves a lower bound, while a replacement
can count rows in both sources and overstate the total. Neither is a claim that
history was lost. A run or inspection that could not count the active file also
names the closed `reason` in its report, so the status and the fault behind it
are readable from the same document. Retained counts are not the recorder's
cumulative `attributed` and `readings` counters, and neither is a journal
reader's `--max-records` query cap.

A `plan:` line gives one firing's counts: `archive` sealed sources to compress,
`reconcile` duplicate pairs to settle, `heal` sidecars to repair,
`sealed repair` sealed sources whose metadata will be re-derived from the file,
`stale marker` rewrite markers whose source is gone, `orphan` sidecars with no
archive, and `trim` and `delete` evictions. A `retention: deferred` line means
trims and deletes are decided after the first pass has settled the store.

`failures` entries and quarantined actions use closed reasons.
`unverified_plain` means a sealed rewrite's temporary did not scan back to the
bytes written: the source is left in place, the failure is reported, and the
next firing retries. `corrupt`, `truncated_xz`, `bad_xz`, `version_mismatch`,
`trailing_data` and `line_too_long` name faults in the bytes themselves; a run
quarantines the affected file under `quarantine/` rather than rewriting it, and
an operator may inspect or remove it once the cause is understood.

`evictions` counts the trims and deletions a run performed under `age`, `bytes`,
`records`, `age_and_bytes`, `age_and_records`, `bytes_and_records` and
`age_and_bytes_and_records`; every key is always present, and only the bounds
that acted are non-zero. Each action in `actions` also names its reason, and
`failures`, `gaps`, `missing_sidecars`, `corrupt_sidecars`, `orphan_sidecars`
and `sealed_replacing` identify history that could not be processed.
`maintenance` reports whether `retention.json` and the operation's report were
installed, with `state_write_failed` when they were not: archives and evictions
already published stay in place, and the next firing rewrites the state from
what is on disk. A clock baseline that could not be recorded is reported beside
it as `baseline_written: false` with `clock_baseline_failed`. A cleanup that
could not retire the removal records reports `markers_cleared: false` with
`marker_cleanup_failed`; the plain report says
`removal records: not retired; the next firing retries`, and the next firing
retries the retirement. The same flag is set when neither floor record could be
installed, because the records then have no durable explanation. The store is
intact, and the effect depends on whether an earlier baseline exists: a failed
update leaves the earlier reading in place, so the next firing still compares
against it, while a failed first write leaves no baseline at all, and a missing
baseline applies no guard. A failed state write still gives the retention floor
its own attempt, so a deletion the run completed is not later reported as a
missing sequence when the fault was transient. A retry that still cannot replace
`retention.json` falls back to `retention-pending.json`, which every later
read merges with the primary record. When `install_state` cannot install the
floor, it keeps the removal record the completed deletion published: the gap
reader excludes a sequence that record explains, and the record stays as
recovery evidence until a later firing installs the floor. A dry run, a
deferred run and a run that could not start install no state and report
`state_written` as false. A run that published archives and then could not
measure the result reports `retained` as `null` and `reason` as `unreadable`,
and still lists the actions it performed, so the evictions it did are not
hidden by the missing total. Its completed deletions are recorded in the floor
as well, and their removal records are kept until a later firing installs the
floor, so a failed measurement does not leave permanent gaps.

### Compare offline hit predictors

Two targets compare candidate hit predictors against the outcomes this host has
already recorded. They are offline: neither changes admission, cache
composition nor compiler execution.

| Target                   | Writes                                             |
| ------------------------ | -------------------------------------------------- |
| `make predict-dataset`   | `build/predict/history.jsonl`: a redacted snapshot |
| `make predict-benchmark` | `results.json`, `results.md` and `timings.json`    |

`make predict-benchmark` creates the snapshot when it is missing, but only
refreshes an existing one through `make predict-dataset`. The snapshot holds
hashed compile identities and the observed result of each request; it never
holds crate names, arguments or paths. The benchmark replays the snapshot at
each event's admission time, so a predictor is scored only for events whose
admission time was recorded no later than their own outcome; a prediction never
reads a label observed after the moment it was made. Its tables are written to
`build/predict`. The snapshot holds every selected record, so its memory
follows the selected history; the bounded-memory guarantee applies to archiving
and streaming replay, not to dataset export.

The dataset command also reports what the labels rest on. It prints the total
events, the labelled count, the labels withheld for an unverified label time,
the eligible `cacheable` rows and their labels, the unknown rows by outcome
reason, the origins and parser classes, the usable and missing admission times,
the closed-history gaps, and the observer's own journal counts: admitted
requests by cache path and backend, published outcomes, the outcomes that
produced no store row by reason, rows appended (only an `append` result counts;
a compaction and a seal report the rows they retained or released), evictions,
and reading skips and failures. The benchmark's `results.md` carries the same
sufficiency block. The counts keep their denominators separate—all admitted
requests, cache-eligible compilations, retained outcome rows and scored
outcomes—so a small labelled share is visible rather than hidden behind one
ratio. A published outcome can fall into one of four categories: an appended
outcome row, a pre-store omission, a discarded write or an outstanding queued
write. The report does not prove that identity, because it cannot correlate the
terms: the appended total also counts a reading's window summary, the discarded
total also counts evictions, and a queued write still outstanding is not
measured. The observer also says when the omission evidence is incomplete: an
event written before the reason existed counts as unrecorded rather than as a
measured `none`.

Label loss is also broken down by sccache server generation. A store row names
the generation its reading observed as a salted digest, so the report can count
labels and losses per generation without recording a process id. Each
generation is printed as its row count and the number of those rows that carry
a label, so a generation that produced only refusals is distinguishable from
one that produced only labels. Only a window the recorder actually attributed
carries a digest: a window whose server changed, a first baseline and an
overflow all count under `unrecorded`, because none of them proves which single
server produced their rows. A history written before the field existed reports
`by generation: unavailable` rather than a measured zero, since no later reader
can recover evidence that was never written.

An outcome row records three separate moments, never one reused as another:

- the UTC decision moment, read where admission is decided rather than derived
  from the later label time;
- the UTC completion moment, when the launch's group completion was handled;
- the label-availability moment, when the supervisor accepted the evidence
  that justifies the row's label: the statistics reading for a counter-window
  label, or the shim marker for a request label.

The availability moment is the row's own `observed_at`, and
`label_time_provenance` states whether that time is proof. The current recorder
writes `verified` for both kinds of row. A counter-window hit or miss is dated
at the statistics reading that produced it. A request-labelled hit or miss is
dated when the group's scope empties and the supervisor reads the shim marker;
no statistics reading is involved. A row without `label_time_provenance`
predates it, proves nothing about when its label became known, and is withheld:
the historical observation time is a lower bound, never a release time. The
snapshot states the same fact as `label_observed_verified`, and a version 3 or
later event that omits it, or sets it to a non-boolean, is refused.

The row also carries a bounded attempt identifier and the supervisor generation
that wrote it. The pair names one invocation: an exact repeated append is an
idempotent duplicate and a contradictory pair is excluded, rather than resolved
by picking a winner. Neither token contains a path, argument, process
identifier or host name.

Availability is the only label-release boundary. The benchmark releases a label
to a prediction only when it became available strictly earlier than that
prediction's decision; a decision at exactly the availability instant does not
see it. A completion time is retained for provenance and is never used instead.

The store format is version 6 and the snapshot format is version 7. Store
documents of versions 1 to 5 and snapshots of versions 1 to 6 still load, with
the newer evidence reported as `unrecorded` or absent rather than guessed. A
history whose rows predate the availability marker reports
`insufficient label-availability times` until new rows are recorded, and one
whose rows predate the admission field reports `insufficient admission times`.

A counter-window hit or miss label is dated when the statistics reading that
produced it returned, not when the compilation finished. sccache exposes no
label before that reading, so the recorded time is the earliest moment the
label could have been known. A request-labelled hit or miss does not use a
reading: it is dated from the shim's marker evidence, when the group's scope
emptied and the supervisor read its marker. In both cases the benchmark never
releases a label earlier than its recorded time. The current store row states
`label_time_provenance: "verified"`, because the recorder that wrote it is the
one that dates every row, whichever way it was labelled. A version 1 or 2 row
cannot prove which code dated it, so the dataset command marks every one of its
label times unverified. The benchmark withholds an unverified label rather than
scoring it, and reports the count as `unverified_label_time` in both the
command's output and `results.md`. A snapshot's own event carries the same
marker, so a store history recorded by the current release is scored, and an
older one is withheld until new rows replace it.

When a restart finds an active store whose header names an older format, it
closes or rewrites that file before recording resumes, so no new-format row is
ever written beneath an older header. A downgraded release therefore reports
`version_mismatch` for the store rather than a corrupt row. The upgrade keeps
the old rows and, in segmented mode, costs one extra closed segment on the
first restart.

The recorder reads statistics at a quiet point. It no longer requires an empty
queue, but every boundary, including a baseline, waits until no cached group is
moving and no detached cache work is draining. A compilation still in flight
would move counters into the next window without belonging to it. A launch
during the query discards the reading. sccache 0.14 exposes only aggregate
counters, so a mixed window of concurrent requests stays `unknown`; the host's
label rate is a property of its workload, not a number the recorder can
promise. Its debug log can be configured to print per-compilation hit or miss
lines, but that log is not a supported API and names compiler outputs, so the
recorder does not parse it.

The commands behind those targets take explicit paths:

<!-- tested-example: buildlimits-predict-commands -->
```bash
build-limits-predict-dataset --output build/predict/history.jsonl
build-limits-predict-benchmark --snapshot build/predict/history.jsonl \
  --output build/predict
```

`build-limits-predict-dataset` reads this host's store unless `--store` names
another one, and `--journal-span` or `--skip-journal` control the journal note
recorded with the snapshot. Its `--output` may not name any file it reads: the
active store, a sealed source, a published archive, and the archive a sealed
source will become. That last path need not exist yet. The archiver may publish
it and remove the sealed source while the history is being read, and a snapshot
written there would replace the archive with a document the store cannot read
back. An output inside the sealed or archive directory is refused as well, even
when no inventory has listed its name yet, because the archiver can create a
segment there while the history is read. Such an output is refused with status
2 before any history is read. `build-limits-predict-benchmark` accepts
`--snapshot`, `--output` and `--config`; without `--config` it uses the pinned
parameters in `buildlimits/predict/config.json`. No file the benchmark writes
may name the snapshot, so a destination that reaches it under another spelling
— a relative path, a symbolic link or a hard link — is refused before the run
starts: writing over the history it was read from would make the run impossible
to repeat. The report directory may otherwise hold the snapshot, as the example
above does.

A snapshot with fewer than 2,000 labelled events whose times are verified
produces the status `insufficient data`, with the counts that were seen and the
number of labels withheld for an unverified time. A snapshot that holds no
usable admission time produces `insufficient admission times` instead: its
records cannot show what was knowable before each decision, so no prediction is
reported. A snapshot that records decisions but no verified label-availability
time produces `insufficient label-availability times`: the decision is
trustworthy, but nothing proves when the label became knowable, and more labels
alone do not establish that. A snapshot whose verified availability times run
backwards is refused, because the recorder stamps each row when it accepts the
reading: a later position with an earlier stamp means the clock stepped back,
and the recorded times can no longer order real moments. The history is then
reported as unreadable rather than scored. A history with a handful of usable
admission times, below the configured held-out minimum, produces
`insufficient held-out evidence` rather than a verdict. The report never pads
the history with synthetic rows to reach a threshold, and a negative comparison
is printed as found rather than explained away. Both commands exit with status
0 on success, 1 when the snapshot or store cannot be read or the output cannot
be written, and 2 on invalid usage or an unreadable configuration.

### Adapter environment

The adapters read only their environment, so the same settings work for Cargo,
agents and shells alike.

| Variable                        | Default                         | Effect                                                  |
| ------------------------------- | ------------------------------- | ------------------------------------------------------- |
| `BUILD_LIMITS_SOCKET`           | the supervisor's default socket | Overrides the socket the adapters connect to            |
| `BUILD_LIMITS_UNAVAILABLE_SECS` | `300`                           | How long an adapter waits for an unreachable supervisor |
| `BUILD_LIMITS_HEARTBEAT_SECS`   | `RUSTC_HEARTBEAT_SECS`, or `45` | Interval between waiting and compiling progress lines   |
| `BUILD_LIMITS_RUSTUP`           | `rustup` on `PATH`              | The rustup used to resolve the real rustdoc             |
| `BUILD_LIMITS_COMPILERS_SLICE`  | `buildlimits-compilers.slice`   | The slice whose scopes count as already admitted        |
| `RUST_CLEANUP_LEASE_FDS`        | unset                           | Lease descriptors the adapters stop passing on          |

_Table 3: Adapter environment variables._

The two duration variables take seconds. A value that does not parse, or is not
a finite positive number, is ignored as if it were unset, so a mistyped setting
falls back to the default instead of failing the build.

If a supervisor restart interrupts a request that was already queued, the
adapter starts a fresh unavailability window because that time was spent
waiting for admission. A restart refusal without an interrupted queued request
keeps the original deadline. The
[adapter retry rules](developers-guide.md#adapter-retry-and-unavailability)
describe this distinction.

### Build-tree leases

rust-cleanup's `rust-cleanup-lease` launcher holds a lock on each build tree
and passes the descriptors into Cargo, publishing their numbers in
`RUST_CLEANUP_LEASE_FDS` as comma-separated decimal integers. Both adapters
mark those descriptors close-on-exec before they start anything. Without that,
an `sccache` client that auto-starts its server would hand the lock to the
daemon, which outlives the build, and the tree would stay protected from
cleanup forever. Cargo and the launcher keep their own copies, so the lease
still holds for as long as the build runs. The compiler started by an adapter
does not see the descriptors either.

Only the descriptors the variable names change, and only descriptors 3 and
above. An entry that is not a decimal number in that range is ignored, and the
adapter prints one
`build-limits: warning: ignoring unusable RUST_CLEANUP_LEASE_FDS entries` line
on stderr; the compile carries on. A number that is no longer open is skipped
without a warning.

The adapters then remove `RUST_CLEANUP_LEASE_FDS` from the environment they
pass on, so a nested build cannot mistake a reused descriptor number for a
lease.

## Choose a cache backend

`cache_mode` names the cache that admitted compilers are composed with. The
default, `sccache`, points them at the managed server this supervisor starts,
stops and recovers. `kache` points them at a daemon somebody else already runs.
`direct` composes no cache at all.

| Mode      | Composes with      | Work outlives the group | Recovery |
| --------- | ------------------ | ----------------------- | -------- |
| `sccache` | the managed server | yes                     | yes      |
| `kache`   | an unowned daemon  | no                      | inert    |
| `direct`  | nothing            | not applicable          | inert    |

_Table 4: Cache modes._

The middle column is why the other two follow. sccache runs a cache miss as a
child of its server, outside the compiler's own scope, so the scope can empty
while the compilation still runs; a group's token is held until the server is
verified empty. kache runs the compiler as a child of its wrapper, inside the
group, so an empty scope is the proof itself and the token comes back at once.
A kache group therefore never waits for a server and every detached-only event
-- the start-up stop, the drain release, the recovery transaction -- is absent
in that mode.

### Requirements for kache mode

- kache `1.2.2` or `2.0.0-rc.1`. Other versions are unsupported until the
  verification recorded in
  [ADR 006](adrs/adr-0006-kache-cache-backend.md#on-host-verification) is
  repeated for them. To adopt a release, add it to `tests/kache_host.py`'s
  `SUPPORTED_KACHE_VERSIONS` and run `make test-kache-host` against that
  binary; the check runs for every version in the set rather than skipping, so
  merge the change only once it passes.
- `kache_socket`, naming a daemon that is already listening. The key is
  **required** in kache mode: the supervisor's environment and the requesting
  build's can resolve different kache defaults, so an unnamed socket would let
  the health check accept one daemon while the group talked to another and
  started a second one inside the admitted scope. **The supervisor never
  starts, stops or owns the daemon.** The operator installs and runs it as a
  separate unit; the repository does not ship one. That requirement is the
  operator's to keep: the health check samples the daemon before a group is
  composed, so it narrows the window in which a group is pointed at a stopped
  daemon but does not close it. A daemon that stops between the check and the
  launch leaves the compile to kache's own auto-start on kache 2.0.0-rc.1,
  which creates the daemon inside the group's scope; the stray-process guard
  reports that state afterwards, and no setting of that version prevents it. On
  kache 1.2.2 the supervisor's fixed `KACHE_LOCAL_ONLY=1` setting makes the
  remote-gated daemon start paths inert, so that version does not create a
  daemon here; ADR 006 records the measurement for both versions.
- A `kache_executable` the supervisor can run. A bare name is resolved on the
  supervisor's `PATH`, so configure an absolute path when the supervisor runs
  under a minimal service environment.
- The store kache writes. Name it in `kache_cache_dir` when it is not kache's
  own default of `$XDG_CACHE_HOME/kache` or `~/.cache/kache`: health checks
  only a path the supervisor was told, and a group is only ever pointed at the
  store health checked.

`KACHE_SCHEDULER=0` and `KACHE_LOCAL_ONLY=1` are set in every admitted kache
group. The first stops kache's own scheduler from admitting a compile a second
time under memory pressure, which the pool would never see; the second keeps
its remote backends out of scope. Both are fixed settings of the supervisor,
not tuning knobs.

Writing one backend's settings while another is selected is a configuration
error, not a silently ignored line. With `cache_mode = "kache"`, a document
that also sets `sccache_unit` fails to load with
`setting 'sccache_unit' is only valid when cache_mode is 'sccache', not 'kache'`;
the reverse applies to `kache_socket`, `kache_executable` and
`kache_cache_dir` in `sccache` mode. Switching backends therefore means
removing the other backend's keys, so a mode that was not the one intended
cannot load and quietly do nothing. `direct` names no backend, so every
backend's keys are merely inert there.

Do not set `[cache] ignore_env = true` in a host or project kache configuration
on a host that composes kache. That setting suppresses `KACHE_SCHEDULER` and
`KACHE_LOCAL_ONLY`, so kache's scheduler can admit a compile the pool does not
account for. The supervisor cannot detect this setting; the configuration is
the only place it can be prevented.

If health fails -- the client does not resolve, the store cannot be written, or
no daemon answers on the configured socket -- the build compiles directly with
a notice on standard error and `direct_fallback` as its `cache_path`. Nothing
is held up waiting for a daemon to appear.

A `kache` or `kache-engine` process found outside every admitted scope is
listed in `stray_kache_processes` in the status document, always present so
that an empty list means "none found" rather than "not guarded". When the
reading changes, the guard also writes a plain line to the journal, beginning
`stray kache process outside admitted scopes:`. The guard reports; it never
kills. In kache mode no such process ever holds a token, because no second
admission layer exists to account for.

### What recovery means in each mode

In `sccache` mode, recovery stops the managed server, waits until no live work
can start, releases the tokens that were waiting on it, and restarts it. See
[Recover a retained managed cache](#recover-a-retained-managed-cache).

In `kache` mode there is no service for this supervisor to stop or start, so
`build-limits-recover` answers `no-cache-recovery`. That is the same answer
`direct` gives in [Status](#status): the mode that owns no cache cannot recover
one. `cache_recovery` is accepted in the configuration and does nothing,
because its `starved` default would otherwise make every kache host's
configuration invalid.

## What a build sees

A build that waits for a slot prints one line to standard error, repeated at
the heartbeat interval:

```plaintext
[build-limits] serde: waiting for a compile slot (1 ahead, 45s)
```

A long compilation prints `[rustc-heartbeat]` lines instead. The compiler
itself writes to the caller's own standard streams, received as passed file
descriptors, so Cargo's JSON diagnostics reach Cargo unchanged. When the
managed sccache server is down, a build still runs, uncached, and says so on
standard error. The adapter exits with the compiler's exit code, or ends itself
with the same signal; a signal to the adapter closes its connection, and the
supervisor then terminates that compiler group.

An allow-listed query can finish while every token is held. That exception
keeps a cheap toolchain probe from waiting for admission while Cargo may hold
its host-wide package-cache lock. Outside an already admitted compiler scope,
actual compilations and every uncertain invocation still request a token. Do
not infer that an unfamiliar wrapper or query is safe; the classifier fails
closed.

Run each worktree's gates sequentially within that worktree. Independent
repositories and worktrees may run their gates concurrently: start each gate
once and let real compiles use the admission queue. A healthy pool with every
slot held is normal operation. Check progress with `build-limits-status` rather
than waiting for the whole host to go idle before submitting work.

### Descriptor pressure

When the supervisor is short of file descriptors before it has recorded a
request, it answers `busy`. The adapter retries that refusal with bounded,
jittered backoff under the same unavailability deadline and prints one waiting
line. Once a request is queued, it keeps reporting progress and stays
cancellable. A persistent refusal is an infrastructure error before admission;
the adapter never bypasses admission to execute that compile request directly.

A request whose complete, valid declaration needs more descriptors than the
known total budget receives a final `descriptors` refusal naming the required
count and the budget. Temporary lack of headroom, an unknown budget, or a
truncated declaration that would still fit remain retryable.

If the supervisor cannot accept a connection because of descriptor pressure, it
pauses only its listener and retries on a later tick. The listening socket and
its kernel backlog stay in place, so new arrivals wait while existing requests
and compiler groups continue. This backpressure does not mark admission
unhealthy.

### A real compiler that cannot find libLLVM

A toolchain that ships `rustc-dev` keeps a second `librustc_driver` in
`lib/rustlib/<triple>/lib`. Cargo puts that directory on `LD_LIBRARY_PATH` for
build scripts. If the real `rustc` is run with that value, the loader binds the
duplicate driver, whose `$ORIGIN/../lib` has no `libLLVM`, and the compiler
exits with status 127 before it prints anything. Kani 0.67.0 drives such a
toolchain, `nightly-2025-11-21`.
[ADR 002](adrs/adr-0002-toolchain-library-path.md) records the cause and the
decision.

**Recognize the symptom.** A build script such as `rustversion`'s reads only
standard output, so the failure appears as an empty version rather than as a
missing library:

```plaintext
Error: unexpected output from `rustc --version`: ""

Please file an issue in https://github.com/dtolnay/rustversion
```

**Probe the toolchain Kani drives**, not the repository's own pin, which has no
duplicate and always passes. The probe loads the compiler and compiles nothing,
so it does not need a compile slot:

```bash
KT=$HOME/.rustup/toolchains/nightly-2025-11-21-x86_64-unknown-linux-gnu
RL=$KT/lib/rustlib/x86_64-unknown-linux-gnu/lib
ls "$KT"/lib/librustc_driver-*.so "$RL"/librustc_driver-*.so   # two copies?
ls "$RL"/libLLVM* 2>/dev/null || echo "no libLLVM beside the duplicate"
LD_LIBRARY_PATH=$RL "$KT/bin/rustc" --version; echo "rc=$?"          # 127 if affected
LD_LIBRARY_PATH=$RL:$KT/lib "$KT/bin/rustc" --version; echo "rc=$?"  # 0
```

A duplicate alone does not prove the failure: several `rustc-dev` toolchains
also keep a `libLLVM` in the rustlib directory and start normally. Only a
`rc=127` from the first probe line does.

**What the adapters do.** When `build-limits-rustc` or `build-limits-rustdoc`
runs a real toolchain `rustc` or `rustdoc` (`<root>/bin/rustc` with a
`librustc_driver-*.so` in `<root>/lib`), it prefixes `<root>/lib` to a non-empty
`LD_LIBRARY_PATH` that does not already list it, as the rustup proxy does.
This applies to a compiler admitted by the supervisor and to one the adapter
runs directly inside an admitted scope. Arguments are never changed, and the
proxy, `clippy-driver` and unrecognized compilers see the environment
unchanged. The Clippy and Dylint query exemption affects admission only; it
does not extend loader-path repair to either driver. No operator action is
needed. Processes that were already running keep their old environment.

**What they cannot do.** A build script that Cargo runs, and anything else that
starts a real `rustc` without these adapters, still inherits the poisoned path.
For a Kani-gated suite, put the Kani toolchain's `lib` directory on the path
before running it:

```bash
KT=$HOME/.rustup/toolchains/nightly-2025-11-21-x86_64-unknown-linux-gnu
export LD_LIBRARY_PATH="$KT/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
make test
```

The entry works because Cargo appends the inherited value to the rustlib
directory, and the loader finds `libLLVM` through any listed directory. The
workaround belongs to one toolchain, so repeat the probe and change `KT` when a
Kani upgrade changes the pinned toolchain. Test guards that look only for
`error while loading shared libraries`, such as the one in `theoremc`, do not
match this failure.

## Status

```bash
build-limits-status
build-limits-status --json
build-limits-status --ready
build-limits-status --ready --json
journalctl --user --unit buildlimits-supervisor.service
```

`build-limits-status` shows the capacity, held tokens, waiting requests and
running compiler groups. Guildmaster reports none of these, so the status comes
from the supervisor. The plain-text output also explains an unhealthy state,
the current drain fault and any required recovery action. The `--json` document
adds descriptor limits, the open-descriptor sample, request-owned retention,
the high-water mark and the budget. These are point-in-time diagnostics, not
history; `build-limits-metrics` summarizes history.

When `cache_outcomes = "record"`, status also shows the number of attributed
outcomes and completed readings, and a `cache outcomes retention` line naming
the effective age, byte and record bounds with the active file's retained rows.
Its `retention` object carries the same `limits` document the archive report
uses, beside an `active` snapshot of the writer's current file. The archive
report pairs those limits with a `retained` document instead, whose
`active_records` and `active_bytes` fields describe the same file as the run
left it. Those optional objects and lines are absent when recording is off; the
`retention` object is also omitted when the writer cannot supply its snapshot,
so a status read never fails because history could not be measured. See
[Read the retention diagnostics](#read-the-retention-diagnostics).

The supervisor cannot see a failed archive, retention or watchdog unit, so
status also asks the user manager over D-Bus for failed `buildlimits-*` units
and for pending jobs on them. A failed unit adds a `failed unit <name>` line, a
pending job adds a `pending job on <name>` line, and the `--json` document
gains a `units` object with `failed`, `jobs` and `error`. A host with nothing
to report adds no line. These lines are information: they never change the exit
status below, which stays the supervisor's own. When the supervisor cannot be
reached, the failed units are still named on standard error. If the manager
cannot be read, or answers with a row that does not fit its reply, a
`units unreadable` line says why. Each of the two questions is read on its own,
so a failed unit is still named when only the pending-job question is refused,
and the other way round. Read the same failures in the journal with
[the priority table](#journal-priorities).

| Exit status | Default: health check                         | With `--ready`                                  |
| ----------- | --------------------------------------------- | ----------------------------------------------- |
| `0`         | Query succeeded and the supervisor is healthy | Healthy and `admission.ready` is exactly `true` |
| `1`         | Query or health failure                       | Query or non-truthy health failure              |
| `3`         | Not used                                      | Readiness is false, missing or malformed        |

_Table 5: `build-limits-status` exit statuses._

Success without `--ready`, or `healthy` alone, is not evidence of usable
admission readiness. The status fields describe separate signals:

- `healthy` reports supervisor and token-pool health. It does not say whether
  admission can make progress.
- `caching` reports whether the managed cache was reachable at its last probe.
  Cache reachability does not determine readiness; direct compilation can be
  admitted while sccache is unavailable.
- `restarting` says the supervisor is winding down for a graceful stop. It can
  remain healthy while running groups finish.
- `drain_fault` gives the latest drain reading that still leaves tokens held.
  A live server's readable reading names the visible compiler trees and the
  cached groups that could own them; a failed check names the fault instead.
  `drain_fault_kind` classifies it as `live_work`, `stopped_populated` or
  `manager`.
- `drain_attempts` counts failed drain checks and resets when the drain fault
  clears. A successful live reading that still retains work is not a failed
  attempt.
- `recovery_action` gives operator guidance. A readable live retention names it
  at once, as the fallback wording while automatic recovery is pending and the
  operator command otherwise; a failed drain check names it once the retry
  threshold is reached. `recovery_action_is_fallback` is true when that command
  is only a fallback because automatic recovery is pending. This guidance can
  change independently of admission classification, which uses the immediate
  fault and current recovery outlook.
- `admission.state` is the readiness classification shown below.
  `admission.ready` is true only for `ready`, `saturated` or `draining`.

Each status document is a point-in-time snapshot. Readiness may change after a
query and does not prove that a monitoring consumer observed or acted on it.

Plain status prepends `admission <state>: <reason>` when the state is `blocked`,
`draining`, `closing` or `unhealthy`; `ready` and `saturated` add no line.
Scripts that inspect the first line must account for this prefix. For
provisioning and monitoring, use `--ready` or the JSON readiness field as shown
below.

`--ready` uses the same plain-text or JSON output with the exit-status contract
in Table 5. Use it for provisioning checks and monitoring that need usable
admission:

```bash
build-limits-status --ready
build-limits-status --json | jq -e '.admission.ready == true'
```

For an admission-specific readiness check, inspect `admission` in the JSON
document. Its `state` is one of the values below, `ready` says whether
admission has a current progress path, and `reason` gives a short count-only
explanation without request or group identifiers. `running`, `draining` and
`server_drain` are compiler-group counts from the ledger; `queued` is the
current admission-queue length, even before requester metadata is available.

| State       | `ready` | Meaning                                                                 |
| ----------- | ------- | ----------------------------------------------------------------------- |
| `ready`     | `true`  | The ledger reports capacity available for a compiler group.             |
| `saturated` | `true`  | All slots are occupied; admission can continue when a slot is released. |
| `draining`  | `true`  | Every slot is retained in server-drain, with a current progress path.   |
| `blocked`   | `false` | Every slot is retained in server-drain and operator recovery is needed. |
| `closing`   | `false` | The supervisor is winding down.                                         |
| `unhealthy` | `false` | The supervisor or its token pool is unhealthy.                          |

`draining` reports a present progress path, not a guarantee of eventual
progress. The readiness result is independent of cache reachability: sccache
may be unavailable while direct compilation can still be admitted. A `true`
result does not promise that a queued compile can start immediately; a
`saturated` pool still has to wait for current compiler work to release a slot.
Partial server-drain retention remains `ready` when capacity is available or
`saturated` when all slots are occupied; it is not `draining`. Readiness
failure is an operational signal; it never authorizes releasing tokens or
stopping sccache. Attribution returns a surplus token once the visible work is
covered by the cached groups that can still own it, and the recovery
transaction returns the rest after verifying the stopped-and-empty service.

Under `descriptors`, `open` is the sampled count of open descriptors, or `null`
with a numeric `sampling_errno` when enumeration failed; the text summary says
`unavailable`. Limits of `-1` mean unlimited. These gauges help track headroom;
they do not prove that descriptors are leak-free.

### Start-up refusal

Before it opens the pool, the supervisor requires the managed sccache service
to be stopped and its control group empty, because a live server with no
visible compiler children may still hold accepted work waiting for a Cargo
jobserver token. A live service does not stop start-up: the supervisor has by
then terminated every compiler scope, so no admitted group can still use the
cache, and it stops the service itself under the restart barrier (see
[Restart the supervisor after an upgrade](#restart-the-supervisor-after-an-upgrade)).

Start-up still exits with status 2 before the status socket opens when it
cannot prove the service stopped and empty: the barrier cannot be written, the
manager refuses the stop, the service does not stop within 45 seconds, it is
stopped but its control group still holds processes, or the manager cannot be
queried. `RestartPreventExitStatus=2` in the unit keeps the refusal sticky.
`build-limits-status` cannot connect yet; read the unit instead:

```bash
systemctl --user status buildlimits-supervisor.service
journalctl --user --unit buildlimits-supervisor.service
```

Restore manager connectivity if needed, wait for the cache's control group to
empty or stop the surviving processes, leave sccache stopped, then start the
supervisor explicitly. After a refused stop the restart barrier file is left in
place, at `$XDG_RUNTIME_DIR/buildlimits/cache-recovery`, so the cache cannot
return unaccounted; the next accounted start-up retires it.

### Unhealthy supervisor and drain faults

An internal error or pool failure makes the supervisor unhealthy: it refuses
new work and drains, retaining tokens for any work it cannot yet account for.
If a drain query fails repeatedly, the supervisor reports an operator action
after eight consecutive failures and keeps retrying every 30 seconds. Its unit
uses `TimeoutStopSec=infinity` so that systemd cannot kill the token owner
before work is accounted. Once the drain is accounted, the unhealthy supervisor
exits with status 1 and `Restart=always` may start a fresh instance through the
same start-up checks.

Cancellation or signal termination of a cached build can also leave a token in
the `SERVER_DRAIN` state while the supervisor stays healthy. Attribution keeps
enough tokens to cover the visible compiler trees beyond what the cached groups
that can still own work cover, and returns the surplus; on a busy host the last
token is normally released seconds after the orphaned compilation finishes.
Tokens stay held for visible work beyond the groups' capacity, and the recovery
transaction below is the fallback when that work never ends or cannot be
measured.

## Restart the supervisor after an upgrade

After installing new supervisor code, one command starts it without failing a
queued build, killing a running compiler group, or leaving the host needing
operator action:

```bash
uv tool install --python 3.14 --reinstall git+https://github.com/leynos/buildlimits
systemctl --user restart buildlimits-supervisor.service
```

There is no need to wait for an idle reading first. The supervisor unit must
carry `KillMode=mixed`, described under
[Units the restart relies on](#units-the-restart-relies-on). Without the
directive, a supervisor older than the 2026-10-19 amendment to ADR 001 loses a
build when a restart lands while that build is being placed in its scope. A
newer supervisor refuses such a build as `restarting`, and its adapter retries
it. `KillMode=mixed` is still required because it also keeps the stop away from
the supervisor's other helper commands. The restart works as follows.

1. `systemctl` sends `SIGTERM`. The supervisor stops launching and requesting
   tokens but terminates nothing: every running compiler group runs to its own
   end, and its token returns to the pool when its scope is empty.
2. Builds that are waiting, and builds that arrive meanwhile, stay queued. They
   see only a longer wait.
3. When the last group has finished, the supervisor tells every waiting build
   to try again and exits 0. Each adapter reconnects, up to the five minutes it
   allows for an unreachable supervisor, and is queued by the new code. A build
   already admitted is never retried; it finishes first.
4. `systemd` starts the new code. It terminates any surviving scope, stops the
   managed cache if it is still running, proves it stopped and empty, and only
   then opens the pool and reports `READY=1`. The cache is started again behind
   that notification, so it is back within seconds.

`systemctl --user restart` does not return until the new supervisor is ready,
which can be as long as the longest running compile. While it waits, from
another terminal:

```plaintext
$ systemctl --user status buildlimits-supervisor.service
● buildlimits-supervisor.service - Compile admission supervisor
     Active: deactivating (stop-sigterm) since Sun 2026-10-18 21:33:18 CEST; 2s ago
   Main PID: 3338429 (build-limits-su)
     Status: "Stopping: waiting for running compiler groups to finish"
$ build-limits-status
capacity 4, held 2, healthy, restarting once running groups finish, caching through sccache
no requests waiting
g1 running (cached): cargo check in /home/owner/project, 2.3s
g2 running (cached): cargo check in /home/owner/other, 41.0s
```

Waiting requests appear under `waiting` as usual. When the restart is done,
`systemctl --user restart` exits 0 and the unit reads
`Active: active (running)` with the new `Main PID` and
`Status: "Compiler admission ready; managed cache may start"`. In the journal,
the old instance logs `stopping: finishing running compiler groups before exit`
and the new one logs
`start-up found a live managed cache … stopping it under the restart barrier`
followed by `admitting up to N compiler group(s)`. Until the next cache poll, a
few seconds, groups the new supervisor admits compile without the cache, as
after any cache restart.

If the groups that remain are cached ones that ended by signal, their tokens
return once the server no longer shows work those groups could own, or after
the recovery transaction described below verifies the cache stopped and empty.
The stopping supervisor opens that transaction by itself whenever a retained
drain remains, and the restart continues when it completes. Only the graceful
stop does this; the immediate stop below refuses the queue and cancels the
groups instead.

`systemctl --user stop` performs the same graceful stop, except that nothing
starts the new code: waiting builds keep retrying for the five minutes their
adapters allow for an unreachable supervisor, and then fail.

If waiting is not acceptable, cancel the running groups instead. `SIGINT` is
the immediate stop: the queue is refused as `unhealthy`, every running group is
terminated, and `Restart=always` brings the supervisor back through the restart
barrier.

```bash
systemctl --user kill --signal=SIGINT buildlimits-supervisor.service
```

Two limits apply. The first restart onto a release that contains this behaviour
is performed by the previous release's `SIGTERM` handler, which still cancels
running groups; make it at a quiet point. And a user-manager shutdown also sends
`SIGTERM`: the manager's own timeout ends the wait, guildmaster returns the
pool, and the next start-up terminates any surviving scope.

### Units the restart relies on

The restart relies on these directives in `buildlimits-supervisor.service`. All
but `KillMode=mixed` are the ones the role has always shipped; a role that
changes any of them changes the restart's safety.

```ini
[Service]
KillMode=mixed
Type=notify
NotifyAccess=main
Restart=always
RestartPreventExitStatus=2
TimeoutStopSec=infinity
```

`KillMode=mixed` makes a stop send `SIGTERM` to the supervisor's main process
only. The default, `KillMode=control-group`, sends it to every process in the
unit's control group, including the `busctl` that the supervisor is running at
that moment to place a newly admitted compiler in its transient scope. A
restart that landed in that window killed the `busctl`, and the build was lost
with the journal line `cannot create buildlimits-<pid>-<group>.scope:` and
nothing after the colon. With `mixed`, systemd sends `SIGKILL` to whatever is
left in the control group only after the supervisor has exited, so a stray
process can no longer hold a stop open under `TimeoutStopSec=infinity`. Running
compilers are unaffected either way: they live in their own scopes under the
compilers slice, outside the supervisor's control group.
`buildlimits-sccache.service` keeps the default kill mode, because its stop is
the recovery transaction's stop and must leave its control group empty.

A host provisioned before this directive existed still runs the default. To
check, and after the role has rewritten the unit and
`systemctl --user daemon-reload` has run, read the loaded value:

```bash
systemctl --user show buildlimits-supervisor.service -p KillMode
```

```plaintext
KillMode=mixed
```

Until it reads `mixed`, a restart that lands during a placement is still
survivable, because the supervisor refuses such a request as `restarting` and
its adapter retries it, but a stop also signals the supervisor's other helper
commands (cache probes and stop jobs), which the supervisor then has to retry.
The immediate stop is unaffected by the kill mode: `systemctl kill` signals the
whole control group unless `--kill-whom=main` is given.

`Type=notify` makes `systemctl restart` return when the new supervisor is ready.
`TimeoutStopSec=infinity` stops systemd from killing a supervisor that is
waiting for running groups. `Restart=always` with `RestartPreventExitStatus=2`
brings the supervisor back after a health failure or `SIGINT`, but leaves a
start-up that needs an operator down. The unit must carry no `ExecReload`, and
`buildlimits-sccache.service` must not be bound to the supervisor with
`PartOf=`, `BindsTo=` or `Requires=`, so that restarting the supervisor never
stops or restarts the cache by itself. The cache's restart barrier stays:

```ini
[Unit]
ConditionPathExists=!%t/buildlimits/cache-recovery
```

### A stop that takes long

A graceful stop (`systemctl stop` or `restart`) waits for every running
compiler group to finish and be accounted for, and nothing cancels it. That
includes work a finished cached build left in the cache server, so a stop can
outlast the longest compile. The supervisor says so instead of hanging
silently, staged from the configured drain timeout (120 seconds by default):

| Stop has lasted | `stop_stage` | Journal priority | What the supervisor writes                          |
| --------------- | ------------ | ---------------- | --------------------------------------------------- |
| under 1 timeout | `draining`   | none             | No progress report; this is a normal graceful stop. |
| 1 timeout       | `slow`       | warning          | A `stop slow` line and a `stop_progress` record.    |
| 5 timeouts      | `blocked`    | err              | A `stop blocked` line and a `stop_progress` record. |

Each `stop_progress` record names the current stage in `stop_stage` and reports
the elapsed time since the stop began in `stop_seconds`. For example,
`stop_stage=slow` and `stop_seconds=120` mean the stop has lasted two minutes.

While the stop is slow or blocked the report repeats every 60 seconds, or every
half drain timeout when that is shorter. Each line counts running, draining and
server-drain groups and the tokens they hold; it never names a request. During
a slow or blocked supervisor stop, queued adapters name the stop and its stage
in their heartbeat lines. They keep waiting while the supervisor accounts for
retained compiler work. The status command describes the accounting wait for
graceful and immediate stops.

Stop-reporting failures are isolated. The supervisor writes a warning with the
failed operation and exception class, then records `stop_progress_failed` with
`stop_progress_reason` (`claim`, `render`, `publish` or `notify`) and
`stop_progress_failure_count`. The count is one for a failed operation, or
aggregates multiple unexpected notification errors. The diagnostic omits
exception text and request or group identifiers. A queued adapter that has gone
away still uses the normal failed-reply cleanup path; its send failure is not
counted as a stop-report failure. A failed journal write still allows the
supervisor to send the progress metric. A rejected metric appears as
`MetricRejectedError` in the journal when logging is available.

`build-limits-status --json` shows the same stage as `stop_stage` (`none`
outside a stop). The plain output leads with a `stop blocked` or `stop slow`
line. Nothing is killed because a stop is blocked: wait for the groups to
finish, or send `SIGINT` as shown above to cancel them.
[ADR 018](adrs/adr-0018-bounded-supervisor-stop-reporting.md) records the
decision.

## Recover a retained managed cache

An interrupted cached build can leave accepted work inside the managed sccache
server after its compiler scope has emptied. While the server still shows a
compiler tree that no running or draining cached group could own, admission
keeps the token and `build-limits-status` reports the condition:

<!-- tested-example: buildlimits-recovery-status -->
```plaintext
capacity 4, held 2, healthy, caching through sccache
drain fault kind: live_work
drain check failed; tokens retained: retained detached work: 2 visible
compiler root(s) in the live sccache server, beyond the 1 cached group(s)
that may own them
fallback recovery action: Automatic recovery of the managed sccache service is
pending and needs no operator action yet. As a fallback only, if it does not
start or complete, run build-limits-recover to stop the service under the
admission barrier, verify it is stopped and empty, and release the retained
tokens; tokens stay held until attribution covers the visible work with other
cached groups, or that verification succeeds.
cache recovery idle: automatic recovery may start in 212.0s
waiting 9.0s: cargo check in /home/owner/project
g1 server-drain (cached): cargo check in /home/owner/project, 88.0s
g2 running (cached): cargo build in /home/owner/other, 30.0s
```

Here one tree is the running group's own compilation and one is the ended
group's orphan. When the orphan ends, the count falls to the running group's
capacity and the retained token returns once that lower count has held for five
seconds of one-second polls. If the running group finishes first instead, its
own token returns and the orphan's token stays held, because no cached owner
remains to cover it. The `cache recovery idle` line is the fallback: if the
orphan never ends, reaching the stale limit opens the automatic transaction.
Its stop still waits for cached compiles to finish, and visible roots can delay
it for the additional 600-second roots grace before the cache is verified empty.

Each prefix is one rendered line; the fault line is wrapped here to fit the
page. A live reading whose extent cannot be read keeps the older wording
(`visible compiler roots=unknown`) and installs the operator guidance described
below, because attribution cannot release anything without a count.

A live reading never returns a token on its own. A running cached group is
credited with one compiler tree before its compile is visible, so a reading
taken while its request waits to spawn can make another group's orphan look
covered. The supervisor therefore returns a server-drain token only after every
successful reading for five seconds has found the surplus, and an unreadable
reading starts that period again. While a surplus settles, `drain_fault` keeps
the wording the last retaining reading installed, or stays empty if none did. A
verified stopped-and-empty cache, such as the one `build-limits-recover`
produces, needs no settle period and returns its tokens on the first reading.
The period is fixed rather than configurable. It delays an ordinary release by
five seconds, and it does not cover a running group that has no compile of its
own for longer than that: there, attribution can still return the ended group's
token early, as it could before.

Look for the info lines `settle_started`, `settle_restarted` and
`settle_released`. Each gives the cache name, number of groups and longest
elapsed wait in seconds. A restart is counted when a reading fails or drops a
group, even if the group never starts another wait. The `server_drain_settle`
metric carries the matching group count under that operation name and the
duration in `settle_seconds`. Sum the counts for each operation over the
interval of interest. Unchanged polls emit nothing. `server_drain_released`
also gives `settle_seconds`, zero for an immediate release without a prior wait.

On both events, `settling` gives the number of groups still waiting after the
reading. Use the latest value, without summing it. The `settle_reason` field
distinguishes a new wait (`selected`), a failed reading (`failed`), loss of
selection (`unselected`), a stable surplus (`settled`) and proof that the cache
stopped empty (`verified_empty`). The info lines show the same count and
reason. An immediate verified release needs only the release record and its
notice.

Elapsed time, idle CPU and a missing compiler process are never proof of
completion. A visible count is not a proof of completion either: it retains
enough tokens to cover the visible roots beyond what the cached groups still
running or draining can own, and returns any surplus. The strict
stopped-and-empty accounting is still what completes a recovery transaction,
and a visible count never stands in for it. The transaction performs it in four
phases, at most one per supervisor tick:

1. `quiescing` writes the restart barrier,
   `$XDG_RUNTIME_DIR/buildlimits/cache-recovery`, which the cache unit's
   `ConditionPathExists=!` honours, so the cache cannot return early.
2. `stopping` asks the user manager to stop the cache.
3. `accounting` waits until no token waits and the strict stopped-and-empty
   accounting succeeds. Attribution may already have returned some tokens; this
   phase proves that the stop itself left nothing behind.
4. `restarting` removes the barrier, then starts the cache again.

For an automatic recovery transaction, if attribution returns every retained
token before the stop is issued, the transaction ends without stopping the
cache: it clears the barrier, restores composition and records
`cache recovery: attribution returned every retained token; the cache was not
stopped`.
Nothing is left for the stop to prove, and the restart is avoided.

With the default `cache_recovery = "starved"` policy, the supervisor opens a
transaction by itself when a retained drain holds a token while requests wait.
Attribution has already released everything the visible work did not cover, so
the remaining token is held for work beyond the cached groups that could own
it. The trigger's evidence is the retained drain's age: it opens after 300
seconds without a break. A partial release restarts that age for the groups
that remain, so a newer drain never inherits an older one's proof. The
zero-root proof remains supported for a reading that establishes it, but the
sccache probe no longer produces one while a token is retained, because
attribution releases every token once no visible work has held for the settle
period. That release is a capacity decision, not proof that no accepted request
remains; start-up and the recovery transaction still require the strict
stopped-and-empty accounting.

Either way the transaction holds new compiles off the cache while it runs, and
it stops the cache only once no cached compile is running. An automatic stop
also wants the cache to show no visible compiler roots, but it will not wait
for them for ever. Once no cached compile is running, a root still visible in
the cache serves no admitted request, because every request admitted since the
barrier was written compiles without the cache. If such roots are seen without
a break for 600 seconds, for example because a compile inside the cache has
hung, the automatic stop proceeds anyway, writes a journal line beginning
`cache recovery: stopping the managed cache with compiler roots` and adds one
to the `recovery_roots_deadline_stops` count of the `cache_recovery` metrics
event. The 600 seconds restart from nothing whenever a cached compile starts
moving again, a probe cannot count the roots, or attribution returns the last
retained token. A new drain starts its own grace even if the previous attempt
to restart the cache failed. A count the probe could not read is never treated
as a visible root. While the roots delay the stop, `build-limits-status` shows
`cache recovery: visible compiler roots have delayed the stop for ...`. A manual
`build-limits-recover` never waits for roots, and a faulted user manager still
refuses every stop.

After each transaction the automatic trigger rests before it may act again: 60
seconds after a clean recovery, and 900 seconds after one whose restart was
still refused, so that a cache slow to come back cannot exhaust a second set of
attempts. While a retained drain waits behind that rest, or behind the stale
proof, `build-limits-status` says so:

```plaintext
cache recovery idle: automatic recovery may start in 42.5s
```

Tokens retained beside that line are waiting for the trigger, not stuck. The
line counts down to the instant the trigger can open: while a drain is retained
with requests waiting, it shows the later of the cooldown and the time left to
the stale proof (300 seconds less the drain's age). It appears only while
waiting will open the trigger. A drain that clears, a queue that empties, a
`manual` policy, a faulted user manager or a non-`sccache` cache mode removes
it, and so does a `starved` policy with nothing retained, even during the
cooldown; the `cooling_for` field still reports the rest. A transaction that
ended with its restart refused also keeps its `cache recovery last fault:`
line, during the rest and after it, until the next transaction succeeds. With
`manual`, the supervisor waits for an operator:

```bash
build-limits-recover --wait --wait-timeout 300
```

The command opens the transaction even while compiler groups that use the
managed cache are running or draining, but the stop waits for them, because
stopping the cache would interrupt them; until then the transaction reports
`cache recovery stopping` with the reason as its last fault. Groups composed
without the cache do not hold the stop, and every request admitted while a
transaction runs is composed that way, so a busy queue cannot hold it off. The
command refuses outright only while the user manager's transport is faulted,
because a service whose state cannot be read must not be stopped. A supervisor
in `direct` cache mode manages no cache, and one in `kache` mode manages no
service, so both answer with `no-cache-recovery`; see
[Choose a cache backend](#choose-a-cache-backend).

`--wait` polls the status document every 2 seconds for up to `--wait-timeout`
seconds (300 by default). A failed step is retried after 30 seconds, then 60,
and so on in 30-second steps up to 120 seconds apart; the eighth consecutive
failure logs guidance for the phase. None of these numbers is a deadline for
the accounting (the roots grace above only decides when an automatic stop may
be issued, and the strict stopped-and-empty proof still completes the phase): a
refused stop is retried for as long as the fault persists, and accounting waits
for as long as the drain probe needs. Attribution may have returned some or all
tokens before the stop completes; the phase still waits for the proof. Only the
restart gives up: after eight failed attempts the transaction goes idle with
the tokens already released and the last fault reported.

| Exit status | Meaning                                                                        |
| ----------- | ------------------------------------------------------------------------------ |
| `0`         | The transaction finished and no live cache work retains a token                |
| `1`         | The transaction is still running, was blocked, timed out or ended with a fault |
| `2`         | The supervisor could not be asked, so the transaction's state is unknown       |

_Table 6: `build-limits-recover` exit statuses._

Verify the outcome from the supervisor, not from elapsed time:

The `held`, `drain_fault`, `drain_fault_kind` and `caching` fields below are
cache-recovery diagnostics, not generic admission readiness. For provisioning
or general monitoring, use `build-limits-status --ready` or check
`.admission.ready` in the JSON document. A successful status query or `healthy`
alone reports process and pool health, not usable admission. Keep health-only
checks where process health is the intended signal.

```bash
build-limits-status --json | jq '{held, drain_fault, drain_fault_kind, caching}'
```

### What to do when status shows a retained drain

Read the `drain check failed` line, then the `cache recovery` line and any
action line.

- A live reading naming visible compiler roots is normal: attribution has
  already returned every token the visible work did not need to cover, and the
  rest return as other cached groups can cover that work. If a
  `cache recovery idle: automatic recovery may start in Ns` line is present,
  the fallback transaction will open no sooner than `N` seconds without an
  operator; a partial release restarts the countdown for the groups that
  remain, so `N` can grow. Keep waiting; do not escalate and do not run
  `build-limits-recover` yet. Escalate only if the line disappears with the
  drain still retained and requests still waiting, or the current countdown
  reaches zero without a `cache recovery quiescing` line appearing.
- A `fallback recovery action:` line means automatic recovery is pending and
  needs no operator action yet. The `drain check failed` text says whether
  attribution can act: `visible compiler roots=unknown` means the count could
  not be read, while a named root count means attribution is tracking visible
  work. Both wait for the trigger.
- `cache recovery quiescing`, `stopping`, `accounting` or `restarting` is the
  recovery under way. Keep waiting while its attempts stay below eight.
- `required recovery action:` is a real instruction when the work will not end
  on its own. It appears under the `manual` policy, for a faulted user manager,
  for a stopped cache that is not empty, or after a phase used its eight
  attempts. Under `manual`, attribution can still return a readable live token;
  run the command if the work does not end. A refused restart keeps its
  `cache recovery last fault:` line.

The `--json` document backs the lines. Under `cache_recovery`, `automatic` says
whether the cache mode and policy let the trigger act, `opens_in` is the
seconds the idle trigger still waits on time alone (`null` when waiting will
not open it, or a transaction is running), and `pending` says a recovery is due
or under way without an operator. At the top level
`recovery_action_is_fallback` is true when the text of `recovery_action` calls
the command a fallback. The journal says
`drain recovery is pending automatically; operator action is only a fallback`
in that case, and `drain requires operator action` otherwise.

Operators upgrading from a supervisor that printed
`required recovery action: Run build-limits-recover …` for every live-work
fault should expect the label and text above for the automatic policy. The
countdown line itself is unchanged, so instructions that tell agents to keep
waiting on it need no edit; instructions that escalate on a live-work fault
with no `cache recovery` line are now rarely triggered, since that picture only
remains for faults that waiting will not cure.

Success is `drain_fault: null` and `drain_fault_kind: null`. A waiting request
can take a released token at once, so `held` may settle above zero; that is the
queue moving again. `caching: false` only says the last reachability probe
found no server; a cache that stays down costs cache hits, not correctness.

Read the fault kind before acting, because stopping the cache is the right
answer to only one of them:

| `drain_fault_kind`  | Meaning                                                                                             | Action                                                                                                                                                                                                                           |
| ------------------- | --------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `live_work`         | Live server work beyond the cached groups that could own it, or a live count that could not be read | Under `starved`, wait: tokens return as attribution covers the visible work with other cached groups, and the countdown opens the fallback stop. If the count is unreadable and no countdown appears, run `build-limits-recover` |
| `stopped_populated` | The cache is stopped but its control group still holds work                                         | Inspect the surviving processes and wait for them to exit; tokens stay held until then                                                                                                                                           |
| `manager`           | The cache's state could not be read at all                                                          | Restore the systemd user-manager transport. Do not stop or restart the cache                                                                                                                                                     |

_Table 7: Drain fault kinds and their remedies._

Stopping sccache by hand releases no token, and neither does restarting the
supervisor. Attribution releases a token only from a successful reading, and
the transaction's accounting releases the rest only after the service is
verified stopped and empty. While a transaction runs, a manual
`systemctl --user restart buildlimits-sccache.service` cannot bring the cache
back early, because the unit skips the start while the barrier exists. If the
barrier itself cannot be removed, the transaction stays in its restart phase
until its attempts run out; restore the runtime directory and run
`build-limits-recover` again rather than starting the cache by hand.

A supervisor that dies mid-transaction leaves the barrier behind. Its next
start-up attempts the same accounting: success clears the barrier and starts
the cache, while failure keeps the barrier and refuses to open the pool.

## Metrics

The supervisor and adapters write bounded metric records without request
identifiers to the native journal. `build-limits-metrics` reads them back for a
time window:

```bash
build-limits-metrics --since 1h --max-records 10000 --source all
build-limits-metrics --since 1d --source supervisor --json
journalctl --user BUILD_LIMITS_SCHEMA=1 -o json
```

| Option          | Default | Meaning                                                    |
| --------------- | ------- | ---------------------------------------------------------- |
| `--since`       | `1h`    | The window, as a journalctl relative time such as `1d`     |
| `--max-records` | `10000` | The record cap, from 1 to 100,000; reaching it is reported |
| `--source`      | `all`   | `all`, `supervisor` or `adapter`                           |
| `--json`        | off     | Emit the report, with bounded event history, as JSON       |

_Table 8: `build-limits-metrics` options._

Each query has a 30-second deadline and a 64 MiB output limit; exceeding either
is a query failure, never a partial report. The command exits 0 with a report,
1 when the journal cannot be read, and 2 for invalid options. An empty readable
window succeeds with a warning.

Reports include terminal request rates, outcome and reason counts, nearest-rank
p50, p90, p99 and maximum wait and runtime, queue-depth and held token
summaries, cache-path counts and the direct-fallback ratio. They also summarize
reachability and health transitions, pool failures, refused OOM rankings,
supervisor starts, and adapter outcomes and connection attempts.

Adapter outcomes include `exempt` for a recognized toolchain query. The adapter
records that outcome before exec without wait or runtime fields, so exempt
queries add no samples to the admission wait or runtime distributions.

When outcome telemetry exists in the selected window, the report includes
observed cache-result counts, attribution coverage, reading reasons and skipped
or failed readings, plus store-operation and discard counts. No outcome section
data is inferred for an empty window.

A `ranking` section gives `shim_rank_fallbacks` and `rank_report_failures` when
either is above zero, read from their own records or from `gauges`. Each counts
from the supervisor's start, so it can include observations older than the
window. A restart inside the window adds the new count to the old one when the
count falls; treat the figure as a lower bound across restarts.

The archive command's `archive_run` record carries the firing's status and
reason, its archived, trimmed, deleted and quarantined action counts, the
closed cause each eviction served, the retained logical bytes, row count and
unmeasured entries, the number of failed sequences, the elapsed time, and one
boolean for each maintenance step: whether the state was written, whether the
clock baseline was recorded, and whether the removal records were retired. The
maintenance booleans are published separately from the reason, so a baseline or
cleanup fault that follows another fault stays visible. A retention-only firing
publishes `retention_run` with the same fields, its archived count measured as
zero. Both are closed-vocabulary adapter records and name no path.

The supervisor also writes OpenTelemetry `scope_placement` spans to the native
journal. An adapter writes `adapter_restart_retry` only when it has to retry
because the supervisor is restarting or unavailable. Query spans separately with
`journalctl --user BUILD_LIMITS_TRACE_EVENT=span_completed -o json`; the
metrics command ignores these records. Span fields describe the operation,
elapsed time, bounded outcome and failure category, known stop mode and retry
attempt. They do not include compiler arguments, paths or raw errors.

### Summarized success records

By default the supervisor does not write one journal entry for each successful
operation. `journal_success_records = "summary"` changes four families:

- a scope placement that succeeded in under one second, outside a stop, is
  counted in the next `gauges` record, as `scope_placements` with the longest
  of them in `scope_placement_seconds_max`;
- clean outcome-store results are summed into one `outcome_store` record per
  operation each minute and at stop;
- the `admission_selection` span is not written. It recorded whether the host
  was quiet enough to read cache statistics; the decisions are counted each
  minute in `outcome_reading`, as `selections`, of which `selections_quiet`
  found the host quiet; and
- `shim_rank_fallback` and `rank_report_failure` are not written. Each later
  `gauges` record carries the running `shim_rank_fallbacks` and
  `rank_report_failures` totals once they are above zero. The first of each
  kind is still logged as a warning. The reason, operation and category of each
  occurrence are journalled only with `journal_success_records = "each"`.

Other failures, refusals, retries, discarded rows, and placements or store
operations of a second or more are still written as they happen. Apart from
slow clean ones, store results with the same operation and reason that finish
between two reads of the writer share one record, and its `store_discarded`
counts every row lost. The record of a slow clean store operation carries
`store_seconds`. Every `outcome_store` record, in either mode, carries
`store_events`, the number of store operations it stands for; a record without
it was written by an earlier version and stands for one. A diagnostic about an
operation that another record already counts, such as `archive_backlog` after a
seal, carries 0; `stop_timeout` carries 1.

A summary belongs to the time it was written, not to when its operations ran. A
query window can differ at each edge by what one summary holds: a summary
written just inside the window includes operations from before its start, and
one not yet written is missing from it. A `--since` window therefore counts a
summary whole or not at all, and each of its edges can be off by up to one
summary interval (60 seconds for store and decision counts, as for the gauge
snapshots). That bound holds while the journal accepts records. Counts it
refuses are kept and added to a later summary, which can then stand for a
longer period. `build-limits-metrics` says so in `summary_window_note` whenever
its window holds supervisor records, worded as a condition, because the journal
does not say which mode wrote it. Totals over a whole workload are unaffected.

When the supervisor stops it waits up to one second for the store writer, then
reports what the writer finished. If the writer is still working, it writes one
`outcome_store` record with `store_operation` of `stop` and `store_reason` of
`stop_timeout`. Whatever the writer was still holding is not reported, and may
not have been stored. A supervisor that crashes loses the success counts it had
not yet reported. While the journal accepts records that is at most about 60
seconds of them; counts the journal refuses are kept and sent later, so a
longer refusal puts more at risk. To diagnose a problem that needs every
record, set `journal_success_records = "each"` in `supervisor.toml` and restart
the supervisor.

Use this version's `build-limits-metrics` to read these records. An older one
counts each summary as a single store result, and does not say so. This version
reports `newer_shape_records` when a later supervisor wrote records it may
undercount.

When the window holds pressure observations, the report adds a `pressure`
section: the latest descriptor retention and budget, lifetime descriptor and
queue high-water values, listener pauses, drain progress and adapter busy
retries. High-water values are lifetime maxima of the producer, not maxima for
the window. Drain attempt, failure and recovery counters are cumulative
snapshots, so the report shows the largest value observed rather than a sum.

The supervisor terminates and empty-checks every finished group, so drain
progress records only what changes: every failure, pending live work and
recovery, the first success after a different state, and at most one record of
repeated successes per operation every 10 minutes. A window's drain observation
counts therefore exclude routine successes, while the cumulative counters on
each record still include them.

### Supervisor gauge snapshots

A request that has to wait no longer writes a record of its own, and neither
`request_admitted` nor `request_finished` repeats a supervisor-wide count. The
queue depth, held, running, draining and server-drain tokens, capacity and the
descriptor budget arrive on a periodic `gauges` record instead: at most once
every 30 seconds, earlier when one of those counts moves by four or more and at
least five seconds have passed, and once more immediately before the supervisor
stops. The record also carries the interval's queue and held-token peaks, the
lifetime queue high-water mark, the interval it covers and the integral of
queue depth over that interval.

The report's queue summary uses those snapshots. `queue_time_weighted_mean` is
the queue depth averaged over the time each snapshot describes, and
`gauge_coverage_seconds` is the sum of the whole intervals those snapshots
describe. Intervals are not clipped to the query window, so a snapshot whose
interval began before the window counts in full and the reported coverage can
exceed the window's length. A snapshot whose queue depth could not be read
throughout its interval carries no integral: it still counts towards the
coverage but not towards the mean, so an unread gap cannot pull the average
down. The coverage figure therefore measures the intervals the snapshots
describe, not the share of them that fed the mean: do not read
`gauge_coverage_seconds` alone as the measured coverage of
`queue_time_weighted_mean`, because intervals without an integral inflate it.
The maximum queue and held depths take the largest value seen in either shape,
so a window that spans the upgrade keeps describing what an operator saw before
it. `queue_sample_mean` remains for compatibility and is computed only from
records that still carry a per-record sample, such as the rare transition
records that keep explicit gauges. An ordinary new-format window therefore
reports `null` there, and the time-weighted mean is the figure to read.

Deploy the new reader before the new supervisor: an older reader treats
`gauges` as an unknown event and drops it. The migration guide stages the new
release in its own tool directory, so its reader can be checked against the
live journal without restarting or replacing the running supervisor.
`request_queued` is still accepted when reading, so old history remains
readable, but the supervisor no longer writes it.
[Migrating to gauge snapshots](migrating-to-gauge-snapshots.md) gives the
upgrade order and the measured volume change, and
[ADR 009](adrs/adr-0009-supervisor-gauge-snapshots.md) records the decision.

### Routine journal lines

By default the supervisor does not write a plain line for each admission or
each clean finish: the metric records already hold the wait, runtime, outcome
and cache path. Failed, signalled and unstartable compiles are always written.
To see every admission and finish again, for example while following one
group's request and group identifiers, set the variable in a drop-in and
restart the supervisor at a quiet point:

<!-- tested-example: buildlimits-routine-lines-drop-in -->
```ini
[Service]
Environment=BUILD_LIMITS_ROUTINE_LINES=1
```

The routine lines are then written at debug priority, so
`journalctl --user --unit buildlimits-supervisor.service --priority info` still
hides them.

Supervisor records are trusted only when journald supplies
`_SYSTEMD_USER_UNIT=buildlimits-supervisor.service`; adapter records are
self-reported. Journal rate limits and retention can lose history, and the raw
`journalctl` query above applies none of the command's trust filtering.

### Journal priorities

`journalctl --user --priority warning --unit 'buildlimits-*'` is the first
check for trouble, so each fault, recovery and archive state is written at the
syslog priority that matches its meaning. The priority annotates a record that
already exists: no line is added, and the field vocabularies stay free of
identifiers. A healthy host writes nothing at warning or above, and with a
fault injected the same command shows exactly that fault.

The native metric records carry the priority in journald's `PRIORITY` field.
The tables below name each state and the priority it is written at. Every other
state is written at info (6).

| Event                   | State                                                                                                    | Priority | Meaning                                                                                                                       |
| ----------------------- | -------------------------------------------------------------------------------------------------------- | -------- | ----------------------------------------------------------------------------------------------------------------------------- |
| `cache_recovery`        | `recovery_exhaustions` > 0                                                                               | err      | A recovery step ran out of retries; an operator must act.                                                                     |
| `cache_recovery`        | `recovery_failures` > 0                                                                                  | err      | A recovery transaction ended with an unresolved fault.                                                                        |
| `cache_recovery`        | `recovery_stale_openings` > 0                                                                            | warning  | A recovery opened because a `SERVER_DRAIN` token was held past its threshold.                                                 |
| `cache_recovery`        | `recovery_roots_deadline_stops` > 0                                                                      | warning  | The cache was stopped on the roots deadline instead of the proof.                                                             |
| `cache_recovery`        | `recovery_attempts` > 0                                                                                  | warning  | A recovery step failed and will be retried.                                                                                   |
| `cache_recovery`        | `phase` = `quiescing`                                                                                    | warning  | A recovery transaction opened.                                                                                                |
| `cache_recovery`        | `recovery_completions` > 0                                                                               | notice   | A recovery transaction completed.                                                                                             |
| `drain_progress`        | `drain_state` = `failed`                                                                                 | warning  | A drain fault opened.                                                                                                         |
| `drain_progress`        | `drain_state` = `recovered`                                                                              | notice   | A drain fault cleared.                                                                                                        |
| `server_drain_released` | always                                                                                                   | notice   | Tokens held for detached work were returned.                                                                                  |
| `health_changed`        | `health` = `unhealthy`                                                                                   | warning  | Admission is blocked by an unhealthy state.                                                                                   |
| `stop_progress`         | `stop_stage` = `slow`                                                                                    | warning  | A stop has waited longer than the drain timeout for running groups.                                                           |
| `stop_progress`         | `stop_stage` = `blocked`                                                                                 | err      | A stop has waited five drain timeouts; an operator must look.                                                                 |
| `stop_progress_failed`  | always                                                                                                   | warning  | A stop diagnostic failed; check `stop_progress_reason` and `stop_progress_failure_count`.                                     |
| `cache_reachability`    | `reachable` = `0`                                                                                        | warning  | The cache became unreachable and builds compile directly.                                                                     |
| `pool_failure`          | always                                                                                                   | warning  | A pool read, return, poll or device check failed, or cache permission could not be observed (`operation="cache_permission"`). |
| `observation_failure`   | always                                                                                                   | warning  | An observation raised an exception. Control effects continue.                                                                 |
| `internal_error`        | always                                                                                                   | err      | The control loop failed and the supervisor is draining.                                                                       |
| `oom_rank_failure`      | `oom_rank_refusals` is 1 or a multiple of 100                                                            | warning  | A compile ran with its inherited `oom_score_adj` because the ranking was refused.                                             |
| `accept_pressure`       | `accept_state` = `paused`                                                                                | warning  | The listener paused for descriptor pressure.                                                                                  |
| `accept_pressure`       | `accept_state` = `resume_failed`                                                                         | err      | The listener could not be resumed.                                                                                            |
| `request_finished`      | `reason` = `launch_failed`                                                                               | err      | The supervisor could not place a compiler group in a scope.                                                                   |
| `cache_quiesce`         | `quiesce_outcome` = `refused`, `timed_out`                                                               | warning  | A live cache could not be stopped at start-up.                                                                                |
| `outcome_store`         | `store_reason` = `corrupt`, `save_failed`, `seal_failed`, `unreadable`                                   | err      | The outcome store cannot be read or written.                                                                                  |
| `outcome_store`         | `store_reason` = `archive_backlog`, `clock_skew`, `salt_unavailable`, `stop_timeout`, `version_mismatch` | warning  | The outcome store is degraded but still writing.                                                                              |
| `archive_run`           | `archive_status` = `corrupt`, `failed`, `no_headroom`, `unsettled`                                       | warning  | The archive run did not complete.                                                                                             |
| `archive_run`           | `archive_reason` = `clock_baseline_failed`, `marker_cleanup_failed`, `state_write_failed`, `unreadable`  | warning  | The archive run met a fault, even if the run itself completed.                                                                |
| `retention_run`         | `archive_status` = `corrupt`, `failed`, `no_headroom`, `unsettled`                                       | warning  | The retention run did not complete.                                                                                           |
| `retention_run`         | `archive_reason` = `clock_baseline_failed`, `marker_cleanup_failed`, `state_write_failed`, `unreadable`  | warning  | The retention run met a fault, even if the run itself completed.                                                              |

An `unsettled` archive run warns every time it happens, because one run cannot
know whether the previous one was also unsettled; a repeat shows as repeated
warnings on consecutive nights. The archiver's own report still ends with
`status: unsettled` for the same run.

The diagnostic lines the supervisor writes to standard error take the same
priority through a leading `<N>` that systemd reads when standard error is its
journal stream. A terminal or a redirected file never shows the prefix.

| Line                                                                                   | Priority |
| -------------------------------------------------------------------------------------- | -------- |
| `cache recovery needs operator action: ...`                                            | err      |
| `drain requires operator action: ...` (mandatory guidance)                             | err      |
| `internal error; draining before exit: ...`                                            | err      |
| `group <id>: ...` when placement, release or the compiler's exec failed                | err      |
| `group <id>: cannot raise oom_score_adj ...`                                           | warning  |
| `<trigger> recovery of the managed cache: ...`                                         | warning  |
| `cache recovery: <fault>`                                                              | warning  |
| `cache recovery: stopping the managed cache with compiler roots still visible ...`     | warning  |
| a reclaim that could not complete after an interrupted recovery                        | warning  |
| `holding tokens ...` after a failed drain check, and the other drain fault lines       | warning  |
| `holding tokens for ...` after a reading that succeeded but left tokens held           | info     |
| `tokens have been held for visible cache work for <n>s and no recovery is opening ...` | warning  |
| `drain recovery is pending automatically; ...` (fallback guidance)                     | warning  |
| `unhealthy: ...; draining before exit`                                                 | warning  |
| `request accept pressure: ...`                                                         | warning  |
| the cache-unreachable line, `... ; compiling directly`                                 | warning  |
| the cache-unreachable line, `... ; still caching`                                      | warning  |
| a stray kache process outside every admitted scope                                     | warning  |
| the release line that returned tokens held for detached work                           | notice   |
| a cache reachable again, or a stray process cleared                                    | notice   |

The cache-unreachable line has two endings. `compiling directly` means the
cache has been withdrawn and builds compile without it. `still caching` means a
cache that was already composing failed its first periodic probe while the
supervisor owns the cache service: composition stays on, so one slow answer
cannot withdraw it, and the withdrawal is written as `compiling directly` if
the next probe fails too. A cache that was not composing has nothing to keep,
so it settles on its first failed reading and writes `compiling directly`. The
supervisor starts before the cache service it owns, so the first reading that
finds a cache which has never served is not a loss: it writes no line and no
`cache_reachability` record, and a healthy start-up leaves nothing at warning.

A retention is routine while it is young: a cancelled build leaves a compiler
tree for seconds. Once the tokens have been held for 300 seconds without a
break, the supervisor writes one warning for that retention. When automatic
recovery opens for it, the opening line
(`starved recovery of the managed cache: …`) is that warning. When it cannot
open (the `manual` policy, or no request waiting), the
`tokens have been held ...` line is written instead, so a prolonged hold with
the managed `sccache` server appears in `journalctl -p warning`.

In `kache` mode the supervisor owns no cache service to recover and writes no
guidance it cannot honour, so a long hold stays at info and writes no warning.
Do not rely on `-p warning` to find it; read `build-limits-status`, which still
shows the held tokens.

[ADR 015](adrs/adr-0015-fault-priorities-in-the-journal.md) records the
decision and the states deliberately left at info.

## Change the capacity or disable admission

Change capacity only at a quiet point. Confirm with `build-limits-status` that
no tokens are held, no requests wait and no groups run, and keep builds
quiescent throughout. Stop the managed cache first, then the supervisor;
replace the pool only after no process holds the old device; then start the
supervisor before the cache. The supervisor's readiness notification orders the
cache start after its start-up accounting.

To disable admission, restore Cargo's previous `rustc-wrapper` and `rustdoc`
settings and restart the launchers that hold the old environment. Leave the
supervisor running until those processes have gone, so that no compiler still
pointing at the adapters is stranded.

## Admit gating compiles first

Some compiles gate others: a build cannot start compiling its dependants until
a proc-macro crate and a build script have been built, so their queue time is
on the critical path. With `admission_priority = "gating"` the supervisor lets
such a request overtake ordinary compiles in the admission queue. The setting
defaults to `off`, which leaves admission first-in, first-out; turning it back
off and restarting the supervisor restores that order.

A request is gating when its own argument vector says so: `--crate-type`
includes `proc-macro`; or it compiles a `build_script_*` crate as a binary; or
it is a build-script feature probe, reading source from standard input while
writing under `OUT_DIR` or discarding its output to standard output (`-o -`).
The build-script rule is a heuristic. An ordinary binary whose crate name
starts with `build_script_` also counts as gating. Anything the classifier
cannot read with certainty, such as an `@argfile`, counts as ordinary. Running
a build script is not a compile and never reaches the wrapper, and a
build-dependency library looks like any other library, so neither is promoted.

Priority never exempts a request from token accounting: a gating compile waits
for and holds a token like any other, and a predicted cache hit is not treated
differently. It is also bounded. A request overtaken `priority_max_bypass`
times is protected and is admitted before anything later, so ordinary compiles
cannot be starved however many gating compiles arrive. The bound counts
overtakings rather than seconds, so it holds whatever the compile durations are.

The class is recorded whether or not the switch is on. `request_admitted` and
`request_finished` carry `priority_class` (`gating` or `ordinary`), and
`build-limits-metrics` adds a `priority` section with the finished counts and
wait percentiles for each class when the window names a class. In
`build-limits-status`, `admission.queued_gating` and
`admission.queued_ordinary` split the queue, each entry of `queued` carries a
`priority`, and the text output marks a waiting gating request. Comparing the
two classes' waits before and after enabling the switch is the way to judge it.

## Check the admission model

Admission behaviour over time — draining the cache while a queue is busy,
releasing a retained token, noticing a fault — is checked by a FizzBee model
rather than by the state-machine and property tests that cover the runtime.
Nothing about an installed buildlimits changes: the model reads the design and
produces no user-visible behaviour, and the wheel still contains only
`buildlimits`.

### Prerequisites

Model checking runs on x86-64 Linux, because the pinned release asset is
`fizzbee-$(FIZZBEE_VERSION)-linux_x86.tar.gz` and the recipe unpacks that name
from the archive. The Python baseline is 3.14, the same as the package's:
`make model-check` depends on `make build`, which creates `.venv` and installs
the development dependencies with `uv`. Run

```bash
make build
```

once in a checkout that does not have `.venv`, and install `uv` beforehand if
it is absent.

The installer itself needs GNU `make`, `curl`, `tar` with gzip support,
`sha256sum` and `flock` from util-linux. A network connection is needed only
the first time, unless the cache entry is missing or `FIZZBEE_VERSION` or
`FIZZBEE_SHA256` changes. Fetch and verify the binary with:

```bash
make fizzbee
```

The target downloads the release named by `FIZZBEE_VERSION`, checks it against
`FIZZBEE_SHA256`, and unpacks it into a content-addressed directory under the
user cache. It then links `.tools/fizzbee` at the worktree root. A download
that fails, or a digest that does not match, installs nothing: the partial
asset is removed, no cache entry is written, and the link is not created. A
cache entry and link left by an earlier successful install are not removed, so
a later run still finds the last verified checker rather than a partial one.
The binary is never committed and never installed system-wide; `make test`,
`make lint`, `make typecheck` and `make check-fmt` never fetch or run it.

### Run the checks

Two targets cover the two obligations, because they cost very different amounts.

```bash
make model-fidelity
```

runs in seconds. It compares the model's `# maps:` annotations with the
production package and reports any admission event, effect, recovery phase or
fault kind the model does not account for. It runs on every pull request.

```bash
make model-check
```

runs the full matrix in all three model halves and takes minutes. Each
configuration's expectations are judged, and `--fixpoint` re-runs every
configuration that should pass at twice its declared `max_actions` bound, so a
run truncated at its bound is reported rather than passed. Unequal
doubled-bound counts do not by themselves prove a production defect: they mean
the bound is too low or the exploration has not converged, and the model needs
a bound that reaches its fixpoint before its expectations can say anything
about the code. It runs nightly on GitHub runners and can be started by hand
through `workflow_dispatch`.

Both targets are wrappers. The tool itself is available directly, through
`uv run` so it uses the environment `make build` created:

```bash
uv run python -m modelcheck check models/admission/coupling --fizz .tools/fizzbee/fizz
uv run python -m modelcheck check models/admission/transaction --fizz .tools/fizzbee/fizz
uv run python -m modelcheck check models/admission/priority --fizz .tools/fizzbee/fizz
uv run python -m modelcheck drift models/admission/coupling
```

`check` prints one line per expectation, naming the configuration, the
property, the verdict, the fairness assumptions in force and the states
explored. `--only CONFIG[:PROPERTY]` narrows the report and the matrix traces
`--save-traces` writes, without narrowing the check, the exit status or the
fixpoint comparison; a failed comparison's trace is kept for every
configuration, whatever `--only` selected. `--bounds routine` selects the bound
set a model declares. Routine is the only set implemented today: any other
value is refused with status `2` rather than falling back to the routine
bounds, because a run that checked different bounds from the ones it named
would be reported as the run asked for. `--json PATH` writes the judgements as
JSON and `--save-traces` keeps each counterexample's normalized trace under the
model's `traces/` directory.

### Exit statuses

Both commands distinguish a wrong model from a tool that could not run:

| Status | Meaning                                                                                           |
| ------ | ------------------------------------------------------------------------------------------------- |
| `0`    | Every expectation was met, or `drift` found a clean report.                                       |
| `1`    | An expectation was unmet, a fixpoint comparison grew, or `drift` found an unmapped or stale path. |
| `2`    | The tool could not run: a usage error or an input it cannot interpret.                            |

`check` and `drift` ask different questions but share the statuses. `check`
reports `0` when every configuration meets its expectations; `drift` reports
`0` when the model accounts for every production path it names, and `1` when
the report names a path the inventory does not hold (stale) or an inventory
item the model neither maps nor excludes (unmapped). Either command reports `2`
only when the tool could not run at all.

A `2` is never folded into `1`, and the boundary in the other direction is just
as important. A `2` means the command could not complete and says nothing about
the model; it can be raised after the checker has already run, for example when
the path `--json` names cannot be written. A checker that never started is
different: the command did run, so the matrix records an error judgement naming
the reason and the status is `1`. So is a counterexample whose error graph
exists but cannot be read or parsed. `--fixpoint` changes the second case: the
comparison re-reads each configuration at twice its bound and raises when a run
that should pass has not, so the report is printed and the same missing checker
then ends the command with `2`. A script that treats `1` and `2` differently
should therefore not assume a checker failure keeps the status at `1` when the
fixpoint comparison is asked for. Only `0` is a pass; a job that treated any
other status as one would report green for a model that was never checked.

### Generated artefacts

A run copies its specification into a fresh directory under the git-ignored
`.model-check/` and writes its output there, so the run itself writes no
tracked file. `make model-check` also writes `.model-check/coupling.json`,
`.model-check/transaction.json` and `.model-check/priority.json`, which the
end-to-end tests read. It passes `--save-traces` as well, so each
counterexample's normalized path is kept under
`models/admission/<half>/traces/`. That directory is tracked: the nine
`head-*.json` traces are committed evidence for the incidents the model
reproduces, and a run rewrites the ones it produces rather than adding
untracked files beside them. A trace for a configuration or stage that has no
committed file yet is new, so it shows up as untracked until it is reviewed and
committed. A failed comparison's counterexample is kept the same way, named
`<configuration>-fixpoint-<stage>.json` so it sits beside the matrix's trace
for the same configuration rather than replacing it. A trace is written only
for a counterexample, so a configuration that once failed and now passes keeps
its old file until a maintainer deletes it: the run replaces the traces it
writes and removes nothing else. It also keeps an existing trace when the new
one carries evidence redaction had to withhold: a one-character credential in
the run's environment withholds every decoded state string containing that
character, so such a trace names fewer variables than the model declares and
would replace evidence about the model with evidence about the host. The run
prints the file it left alone, and unsetting that variable lets a later run
record the trace whole. The JSON record names the kind of result each failed
run produced, and a run that reported no exploration time of its own is
recorded with the time the harness waited for it, under a field of its own.
Each captured text in a record's `detail` — the checker's transcript, the graph
when it could not be decoded, or a stopped run's marker line — is cut to 4,000
characters with the cut stated, so one record can hold two captures. The run's
own paths and the values of credential-named environment variables are replaced
before the text is kept, and again in the trace's states once the graph is
parsed, so a committed artefact describes the model rather than the machine
that checked it. The graph is read before any of that happens, so a replacement
cannot turn a valid graph into an unparsable one or make two states compare
equal. Credentials shorter than six characters are replaced only where they
stand alone, and a one-character value is replaced only where it is a value —
after `=`, between quotes, after the label a checker prints beside it, or as a
whole decoded state value — so a boolean flag cannot rewrite every state count.
A decoded state string that still contains a one-character credential is
withheld rather than recorded, and state variable names withheld to the same
marker are numbered so that every variable survives under one name throughout
the trace. A one-character credential embedded inside a longer token of free
diagnostic text — `Error: prefix#` for a credential of `#` — is not recognized
and stays in the record. If a credential of two or more characters survives any
replacement, including under an equivalent JSON escape spelling, the text
holding it is withheld rather than recorded and the record says so. Read a
generated artefact before sharing it.

The end-to-end tests that read these artefacts are opt-in because they need the
binary:

```bash
BUILD_LIMITS_MODEL_CHECK=1 uv run pytest -n 0 -m fizzbee tests
```

Model authoring, the split into two halves and the developer's guide's account
of the materializer are in the [developer's guide](developers-guide.md) §11.6.

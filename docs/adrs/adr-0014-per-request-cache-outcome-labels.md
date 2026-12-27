# Architectural decision record (ADR) 014: per-request cache-outcome labels

## Status

Proposed. The decision is implemented on the issue #107 branch; accept this
record when that work merges. It supersedes the label-attribution parts of
[ADR 011](adr-0011-cache-outcome-admission-time-and-label-loss-accounting.md):
D3's quiet-point rule remains the fallback, and ADR 011's rejection of
per-request signals no longer holds for the sccache backend. It refines the
recorder in [ADR 005](adr-0005-cache-outcome-recording.md) and uses the
evidence boundary in [ADR 007](adr-0007-cache-outcome-observation-port.md).

## Date

2026-12-09.

## Context and problem statement

[Issue #107](https://github.com/leynos/buildlimits/issues/107) reports that
recording labels nothing on a continuously loaded host. Over six hours the
production supervisor published 57,016 `cache_outcome` events, none labelled
`hit` or `miss`: 56,810 (99.6%) were `window_overflow`, 146 `no_baseline` and 60
`mixed_window`. ADR 011 accepted "a low label rate with a visible reason
distribution" because sccache's aggregate counters cannot identify one request
and a baseline needs a point where no cached group is moving. A host with four
always-busy tokens never reaches that point, so the accepted rate is zero and
the prediction benchmark has no labelled data.

The issue proposed reading sccache's per-compile debug log. A verification
spike on sccache 0.14.0, the version the production host runs, rejected that
source; the evidence is in D1. This record records the design adopted instead:
run the compiler through a thin shim, because sccache itself decides, per
request, whether a compiler runs. kache cannot use that design (D1d) and is
labelled from the event log it writes (D9).

## Decision drivers

- Never guess a label. A request whose evidence is missing or inconsistent
  stays `unknown` with a closed reason.
- Label every request independently of what else is running. No quiet point,
  baseline or counter arithmetic may be required.
- Leave the compile unchanged: exit status, standard streams, jobserver
  descriptors and the sccache cache key must be exactly what they are today.
- Enable it with a buildlimits release and a version bump alone: no sccache
  restart, no sccache configuration, no log files.
- Keep the observation-only boundary of ADR 005: recording never influences
  admission, ordering, tokens or scheduling.
- Keep the counter-window method working where the new evidence is
  unavailable, and keep existing history readable.

## Evidence from the verification spike

Everything below was measured against sccache 0.14.0 (the version the
production host reports through `sccache --version`) using an isolated
`SCCACHE_DIR` and a private `SCCACHE_SERVER_PORT`, so no shared server was
touched. The source anchors are the `v0.14.0` tag.

### D1: why the debug log cannot label a request

- With `SCCACHE_LOG=sccache::compiler::compiler=debug,sccache::server=debug`
  each compile logs `[crate]: get_cached_or_compile: [argv]`,
  `[crate]: Hash key: <digest>`, then `Cache hit in`, `Cache miss in`,
  `Cache none in` or `Cache timed out`, and a final `compile result:` line.
- For Rust the bracketed tag is `parsed_args.crate_name`
  (`src/compiler/rust.rs`, `output_pretty`), not an output path. Only the
  argument line names `--out-dir`, and it is a separate, earlier line.
- No line carries a request or task identifier. Four concurrent compiles of one
  crate in four directories produced four identical result blocks, so the
  output path cannot be joined to a result. Hash keys cannot separate them
  either: identical sources share one key whatever the output directory.
- The result lines are not one line per compile. `Cache miss in` is also logged
  for compiles that then fail or are not cached; a hit whose extraction fails
  logs `Cache hit in` and `Failed to decompress object` and then compiles; and
  the final `compile result: cache hit` and `cache error` lines carry no crate
  tag at all.

The issue's join precondition therefore fails, and ADR 011's objection to
parsing a debug log (an unsupported wording, no request identity) stands.

### D1a: what sccache does with the compiler it is given

sccache runs the configured compiler executable itself, with the requesting
client's environment, and only runs a *real* compile when the request missed or
a hit could not be extracted. Per request it calls the compiler as follows:

| Call                                                                         | argv signature                                     | When                         |
| ---------------------------------------------------------------------------- | -------------------------------------------------- | ---------------------------- |
| dep-info probe                                                               | `--emit dep-info -o <tmp>/deps.d`, no `--out-dir`  | every request                |
| file-names probe                                                             | `--out-dir X --print file-names`                   | every request                |
| the compile                                                                  | `--out-dir X`, no `--print`, ends `--color always` | miss, or failed extraction   |
| detection (`-vV`, `+toolchain`, `--version`, `--print=sysroot`, rlib reader) | various                                            | once per server per compiler |

A hit therefore costs two compiler calls and a miss three; the compile is the
only call with `--out-dir` and no `--print`. A request that sccache cannot cache
(`CannotCache`: incremental, `--crate-type bin`) never reaches the server's
compile path: the client runs the compiler in its own scope with the original
argv.

### D1b: measured behaviour

- **Concurrency.** Four concurrent requests of one crate name in four
  directories, two warm and two cold, repeated three times: the shim saw a
  compile call from exactly the two cold requests every round. Each client's
  environment reached the compiler, including when another client had started
  the server.
- **Failure fallback.** A corrupted cache entry produced a compile call and
  exit status 0, so it is a miss. A syntax error stops at the dep-info probe
  (no compile call, exit 1); a type error reaches the compile (exit 1). Both
  are told apart by exit status, never by the marker alone.
- **Cache key.** The key hashes the sysroot libraries, argv minus paths,
  sources, `CARGO_*` variables and the cwd, not the compiler path or binary. A
  hit created by direct `rustc` was a hit through the shim, and a shim with
  different content, a different path or a different request variable also hit.
  There is no cold start on switch-over, and shim updates cannot churn the
  cache.
- **Cost.** A POSIX `sh` shim added about 2.2 ms per call (21.1 ms against
  23.4 ms for `rustc --print=sysroot`), about 4.5 ms for a hit and 6.7 ms for a
  miss. A Python shim costs 12 ms per call before any import, and importing the
  adapter costs about 110 ms, which is why the shim is shell.

### D1c: two hazards the spike found

- **A shim over a rustup proxy is bypassed.** sccache probes the shim, sees
  that it behaves as a proxy, resolves it to the concrete toolchain `rustc` and
  never calls the shim again. Every miss would then look like a hit.
- **One shim path serves one toolchain.** sccache caches a compiler by path
  and modification time. One shim path wrapping 1.100.1 and then 1.99.1 served
  the 1.100.1 artefact to the 1.99.1 request.

### D1d: what kache does with a request

Measured against the kache 2.0.0-rc.1 and 1.2.2 release binaries (checksums
verified), each with a private daemon, socket and store, driven through a
logging compiler named `rustc`. Both versions behaved identically.

- **Who runs the compiler.** The kache client runs it as its own child, in the
  group's own scope, and only on a miss (`compiler_runs: 1` in the event). A
  hit runs no compiler (`compiler_runs: 0`).
- **Probe calls.** A cold request calls the compiler for `--print sysroot` and
  `--version --verbose`, then once to compile. A warm request made no compiler
  call at all, because kache caches the probes on disk. Touching the compiler
  made 2.0.0-rc.1 re-run both probes and still serve a hit; 1.2.2 made no call.
- **Environment.** The client's environment, including a
  `BUILD_LIMITS_REQUEST_MARKER` value, reached every compiler call.
- **Concurrency.** Four concurrent identical requests produced one `miss`
  (one compile) and three `local_hit` events with no compile: kache single
  flights them.
- **Failure and the rest.** A compile error produced one compile in scope, the
  event result `error` and exit 1. `bin` and incremental requests are cached
  (`miss`, `compiler_runs: 1`), not declined. With no daemon the client
  compiled directly and still logged a miss.
- **The event log.** One JSON object per request is appended to
  `<runtime directory>/events.jsonl`, which is the store when no
  `KACHE_RUNTIME_DIR` is set. Every event carries `ts`, `crate_name`, `result`,
  `compiler_runs` and `cache_key`. A `miss` also carries `rebuilt_paths`, the
  files it wrote. A hit carries no path and no identity: `session_id` is the
  daemon's, not the request's.

Two consequences rule out the sccache design. An empty marker is the normal
kache hit and also what a shim that never ran leaves, so a marker can never
prove a hit; and a compile in the group's own scope is a kache `miss`, not an
sccache `not_cached`. A shim path would also change kache's compiler key and
invalidate an existing store on rollout, which sccache's key does not.

## Decision

### D2: wrap the concrete toolchain `rustc` in a per-compiler shim

For a cached sccache request the supervisor composes `sccache <shim> <args>`
instead of `sccache <rustc> <args>`. The shim is a generated POSIX `sh` script
with the concrete compiler's absolute path baked in. It lives at
`<runtime dir>/shims/<digest>/<basename>`, where the digest covers the shim
format version, the resolved path and the compiler file's identity (inode, size
and modification time), so two toolchains never share a path, a compiler
replaced in place (`rustup update`, a package upgrade) gets a new shim that
sccache cannot confuse with the old compiler, and a changed script gets a new
path rather than a rewritten one. Superseded shims are left in place and
cleared when the runtime directory is. A shim is created once with a temporary
file and an atomic rename, and an existing file is reused only if its bytes are
exactly the expected script. A live shim is never rewritten in place.

The compiler must be concrete and named `rustc`:

- A rustup proxy is never wrapped. The supervisor refuses a path whose
  resolved name is `rustup`.
- The adapter, which already runs in the requester's process, resolves a proxy
  before it asks for admission, by running
  `<proxy> [+toolchain] --print sysroot` and taking `<sysroot>/bin/<name>`. It
  forwards the answer in `BUILD_LIMITS_COMPILER`. Resolution is not cached:
  rustup chooses a toolchain from `RUSTUP_TOOLCHAIN`, `+toolchain`, the
  `rust-toolchain(.toml)` files above the cwd and its override settings, and a
  cache is only correct if its key covers all of those. The cost is about 31
  ms, paid only when `argv[0]` is a proxy.
- Anything else (`clippy-driver`, a name other than `rustc`, a resolution
  failure, a shim that cannot be installed) is not wrapped. That request falls
  back to the counter window (D6) and the failure is counted by a closed reason.

### D3: the shim reports to a per-request marker file

The supervisor allocates one marker path per cached launch under
`<runtime dir>/markers/` and passes it in `BUILD_LIMITS_REQUEST_MARKER` (a name
that does not start with `CARGO_`, so sccache does not hash it). The shim:

- appends `probe` to the marker on a call that is not the compile;
- appends `compile <cgroup>` on a compile, where `<cgroup>` is the call's own
  control group, read from `/proc/self/cgroup`;
- discards every write error, because it must fail open, except that a compile
  record it could not append empties the marker, or deletes it when even that
  is refused, so probes written earlier cannot read as a cache hit (see D4);
- removes `BUILD_LIMITS_REQUEST_MARKER` from the environment, then `exec`s the
  real compiler with its arguments unchanged.

The compile is the call with `--out-dir` and no `--print`. The environment
variable is removed before `exec`, so a proc-macro or a nested `cargo` that
rustc spawns can neither see nor inherit the marker. Mode is never chosen from
the environment: only the supervisor-composed argv reaches the shim.

The supervisor reads and deletes the marker when the group's scope empties and
treats the directory as bounded: it holds at most one file per live group, and
a start-up sweep deletes any file left by an earlier process.

### D4: a request is classified from evidence it can verify

`label_request` is a pure function of the argv class, the exit status and the
marker evidence. It is applied in this order:

| Condition                          | Cache result   | Reason            | Attribution |
| ---------------------------------- | -------------- | ----------------- | ----------- |
| Exit unknown                       | `unattributed` | `exit_unknown`    | `none`      |
| Non-zero exit or signal            | `failed`       | `none`            | `request`   |
| argv is not a compile              | `not_compile`  | `none`            | `request`   |
| sccache cannot cache the argv      | `declined`     | `none`            | `request`   |
| Marker empty or unreadable         | `unattributed` | `shim_unreported` | `none`      |
| A compile in the group's own scope | `not_cached`   | `none`            | `request`   |
| A compile outside the scope        | `miss`         | `none`            | `request`   |
| Probes only                        | `hit`          | `none`            | `request`   |

A marker is read as evidence only when every record in it is complete. The shim
ends each record with a newline, so a marker whose last record has none was cut
short and may have lost the compile that followed it; it is read as empty. The
shim empties a marker whose compile record it could not append, for the same
reason: a lost compile line must never leave probes alone to be read as a hit.
A marker that refuses both writes (a read-only file) is deleted, and a deleted
marker is read as unreported. The shim cannot guarantee this alone, because a
read-only file in a read-only directory can be neither emptied nor deleted. The
supervisor therefore also refuses, as unreported, any marker that is not a
regular file it owns and may write, since only such a marker could have taken
the shim's record.

A compile whose control group is the group's own scope was run by the client,
not the server: sccache cannot cache the request or lost the server mid-build
and compiled in scope (`SCCACHE_IGNORE_SERVER_IO_ERROR` is set). Recording it as
`miss` would claim a server miss that did not happen. `hit` requires positive
evidence that the shim ran (probe lines) and that no compile ran; an empty
marker is never a hit, so a shim that could not write cannot manufacture hits.

The label is dated when the group's scope emptied and the marker was read, and
it carries the same verified label-time provenance as a window label.

### D5: the recorder labels a request without a window

A launch that carries marker evidence (`LaunchPayload.is_request_labelled`) is
kept out of the counter window. It never counts toward the 64-launch bound and
needs no baseline or quiet point. When its `Ended` event carries evidence the
reducer builds its event and row through the existing
`_pair_events_and_records` path, with `window_groups` of one and the new
`request` attribution, then discards the launch.

Those launches still moved sccache's counters, so ending one resets any
baseline, as an overflow does, and a recorder that has seen one does not take
speculative baselines while it holds no windowed launch. A launch still active
at a graceful stop is emitted `unattributed` with `supervisor_stopped`.

### D6: the counter window stays as the fallback

A launch that cannot be shimmed enters the window exactly as before, with the
same reasons. The supervisor counts why a launch fell back (for example
`compiler_unsupported`, `proxy_unanswered` and `shim_is_proxy`; the users'
guide lists them all) in a bounded map shown by status, so an operator can see
why windows still appear. The adapter forwards why it could not name a compiler
in `BUILD_LIMITS_COMPILER_UNRESOLVED`, a closed value the supervisor validates
and strips, and the shim's refusals carry their own closed category.

### D7: version the store and keep history readable

- The outcome store keeps its row shape. The sixth
  version marks that `outcome_attribution` may be `request` and that
  `outcome_reason` may be `shim_unreported` or `exit_unknown`. Version 7 adds
  the kache reasons of D9. A reader at version 6 refuses a version 7 header as
  `version_mismatch` before reading any row, instead of reporting the first new
  row `corrupt`. A restart settles an older active file before the first
  append, as ADR 011 D5 specifies, and the encoder refuses to write a `request`
  row into an older document.
- Versions 1 to 6 stay readable and decode unchanged. No historical row is
  re-stamped.
- The snapshot format is unchanged. Its breakdowns are open count maps, so
  `request` appears as a new key and a version 7 snapshot built from a version
  6 store loads and reconciles. A request row names no sccache generation,
  because no window produced it; it is counted in the existing `unrecorded`
  generation bucket.

### D8: report the label rate and the reasons

`build-limits-metrics` reports `labelled` (rows with a `hit` or `miss` result)
and `label_rate` beside the existing reason and attribution counts, and status
shows the rate and the fallback reasons, so an operator needs no journal query.

### D9: kache is labelled from its own event log, never through a shim

A kache request is composed exactly as the caller sent it. At admission the
supervisor remembers the request (its group, `--crate-name`, absolute
`--out-dir` and start time); when the group's scope empties it joins the
request to the events kache wrote in that interval. The join is pure
(`kache_join.resolve`) and accepts an event only when the log and the admitted
requests agree one to one:

- **Window.** The candidate events are those with the request's crate name and
  a time inside its lifetime, widened by one second either side.
- **Peers.** For a named event, the other admitted requests of the same crate
  whose widened lifetimes overlap are its peers while they are live or still
  awaiting an event. Since each window widens one slack interval at both ends,
  they can overlap across a gap of up to two slack intervals between request
  lifetimes. A peer counts only when the candidate event also falls in its
  widened window and, for a miss with paths, those paths match the peer's
  output directory. If the candidate window includes an event with no crate
  name, an overlapping live or awaiting request can be its peer even when its
  known crate name differs, provided the event fits the peer's time window and
  any miss paths match its output directory. A settled request no longer counts
  as an event allowance after its event has been claimed.
- **Bijection guard.** Every event in the window must have a distinct eligible
  owner: the request itself when its identity fits, or a live or awaiting peer
  whose widened lifetime and identity fields fit that event. Two peers cannot
  each use the same event as their allowance. The join checks for a complete
  assignment with the bounded iterative search in `kache_assignment`; after
  4,194,304 candidate/owner edge visits it fails closed as `kache_ambiguous`.
  The ceiling comes from the 4096-event buffer and 1024-request soft retention
  limit; live requests can exceed that soft limit without increasing the join's
  work budget. More events than eligible owners, an impossible assignment or an
  exhausted budget means a writer the supervisor cannot account for.
- **Miss.** A `miss` event names the files it rebuilt. It belongs to the
  request whose output directory those files sit in; exactly one such event is
  required. Shared directories and multiple matches are `kache_ambiguous`.
- **Hit.** A hit has no identity, so it is accepted only for a request with no
  peer and exactly one event in the window. With a peer it is `kache_ambiguous`.
- **Empty window.** When no candidate event is available, the request is
  `kache_evidence_missing`, even if it has peers. A missing request remains
  eligible as a rival while its widened lifetime can still contain a late
  event, so later requests cannot claim evidence that may belong to it.
- **Claiming.** An event a request consumed is removed, so a later request
  cannot take it. Live requests and ambiguous requests still awaiting evidence
  remain rivals only while a candidate event can fall in their widened windows.
  A settled peer cannot excuse an extra event. A log gap withholds evidence for
  all requests whose windows span the gap. If the first status lookup fails,
  the starting boundary is unknown; the first complete refresh records a gap,
  and requests whose windows span it remain unattributed. Later windows beyond
  that gap can still be resolved.
- **Unavailable log or identity.** A relocated runtime directory or missing
  request arguments yield missing evidence at exit, without a counter window.
  These requests remain possible writers. Unknown crate names or output
  directories match any candidate for that field.
- **Retention.** Keep ended peers while any live request can still use their
  events. When the request limit forces earlier eviction, withhold labels for
  windows that could include an evicted writer's event.
- **Exit.** As for sccache, a failed exit is `failed` and an unknown exit is
  `exit_unknown` before the log is consulted. The sccache argv classes do not
  apply, because kache caches `bin` and incremental requests.

Three closed reasons are new: `kache_evidence_missing` (no event: the log is
absent, unreadable, behind, the starting boundary unknown, or the event not yet
written), `kache_ambiguous` (the log and the admitted requests disagree, or a
hit cannot be told apart from a peer's) and `kache_unmapped` (the event is not
a hit or a miss this record maps: `error`, `skip`, a missing `crate_name`,
`result` or `ts`, or a miss with no paths). An event with no crate name stays
in the candidate window as unmapped evidence; with overlapping requests,
including requests whose known crate names differ, it is ambiguous rather than
assigned to one of them. Each leaves the request `unattributed` with attribution
`none`. A hit label therefore always rests on exactly one hit event, in the
request's window, for its crate, with no other writer.

The log is read incrementally from a saved offset, starting at the end of an
existing file (earlier history is nobody's evidence) or the top of one created
later. Each read is capped at 1 MiB, a line at 64 KiB and the buffer at 4096
events. A partial last line waits for its newline; a malformed or overlong line
is counted and skipped; a log that shrank or whose inode changed is read again
from the top. Every irregularity ends as missing evidence, never a label.

Residual risk. A foreign kache client that builds the same crate name inside a
request's window while that request's own event is lost is indistinguishable
from the genuine event, because a hit carries no identity. The guard catches
the usual case (two events for one request); this one needs a lost event and a
coincident stranger. The join stays best effort, and these limits are tracked in
[issue #122](https://github.com/leynos/buildlimits/issues/122).

The tail's counters (events left unclaimed, malformed lines, resyncs, buffer
overflows, read errors) are summarized in the existing `outcome_reading`
journal event, totalled by `build-limits-metrics` as `kache_evidence`, and
shown by status, so a foreign writer or a broken log is visible.

## Consequences

- On a loaded host every request that reaches sccache's normal path is
  labelled, whatever else is running. Mixed hit and miss concurrency, which
  defeats any counter window, is exact.
- Enabling the feature needs only a buildlimits release and a version bump. The
  server, its environment and its configuration are untouched; the shims and
  markers are created lazily under the user's runtime directory. A long-running
  server keeps serving, because a new shim path is a new compiler to sccache
  and the cache key does not depend on it.
- Every request pays two shim executions on a hit and three on a miss (about
  4.5 ms and 6.7 ms), and a request whose `argv[0]` is a rustup proxy pays one
  resolution (about 31 ms) in the adapter.
- A request that runs outside sccache's normal path, such as an in-scope
  fallback compile, is recorded as `not_cached` rather than `miss`.
- Rollback needs no data change: a release without the shim composes the
  compiler directly and writes version 5 rows again only after an operator
  restores a version 5 store, as for any store version bump.
- The supervisor now owns a small amount of runtime state (shims, markers) and
  must keep the marker directory bounded.

## Alternatives considered

- **Parse sccache's debug log.** Rejected by the spike (D1): no path, no
  request identity, non-unique result lines, and an unsupported wording.
- **One sccache server per cached group.** Not needed. A shared
  `SCCACHE_DIR` works across servers, but it needs a process per group, per
  server size accounting and a change to the drain and cgroup machinery that
  assumes one server.
- **A Python shim, or `build-limits-rustc` itself as the compiler.** A single
  executable path serves every toolchain to sccache, which the spike showed
  gives cross-toolchain hits, and Python start-up costs at least 12 ms per call
  (110 ms with the adapter's imports) against 2 ms for `sh`.
- **A socket report instead of a marker file.** A marker is simpler, needs no
  listener, works when the supervisor is slow and fails open without a
  dependency. A socket would add a trust boundary for no extra evidence.
- **Cache the proxy resolution.** Rejected: it is only correct if its key
  covers everything rustup consults, and the saving is 31 ms for a minority of
  requests.
- **Label a missing marker as a hit.** Rejected: a fail-open shim that could
  not write would then fabricate hits.
- **A shim for kache.** Rejected by D1d: a kache hit leaves no marker, so the
  shim cannot prove one, and a shim path changes kache's compiler key.
- **Join kache hits by `cache_key`.** Not possible: the supervisor does not know
  the key before kache computes it, and the key is a diagnostic only.

## Follow-up

- Record the production label share after the release and the version bump
  on the release pull request.
- A later change may resolve a rustup proxy without running it if its cost
  matters.
- The best-effort limits of the kache join (a hit carries no request identity)
  are tracked in [issue #122](https://github.com/leynos/buildlimits/issues/122).
- kache mode still starts the counter-window recorder, which reads sccache's
  statistics. A request kache labels never uses it, but a kache-only host reads
  a statistics source it does not run. A later change should skip that reading
  when every cached request is labelled.

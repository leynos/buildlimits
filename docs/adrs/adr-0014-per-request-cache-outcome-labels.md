# Architectural decision record (ADR) 014: per-request cache-outcome labels

## Status

Accepted. PR #108 implemented this decision for sccache. It supersedes the
label-attribution parts of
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
request, whether a compiler runs.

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
  before it asks for admission, by running `<proxy> --print sysroot` and taking
  `<sysroot>/bin/<name>`. It forwards the answer in `BUILD_LIMITS_COMPILER`.
  With an explicit `+toolchain` it reports `toolchain_argument` without
  starting a proxy. Resolution is not cached: rustup chooses a toolchain from
  `RUSTUP_TOOLCHAIN`, `+toolchain`, the `rust-toolchain(.toml)` files above the
  cwd and its override settings, and a cache is only correct if its key covers
  all of those. The cost is about 31 ms, paid only when `argv[0]` is a proxy.
- The adapter times the query and answer validation with a monotonic clock.
  It sends optional whole milliseconds in `BUILD_LIMITS_PROXY_MS`, omitted if
  necessary to fit the frame. The adapter attaches the retry identity and
  timing after compiler resolution; resolution values carry only the concrete
  path or closed failure reason. When the supervisor decodes a complete compile
  declaration, `proxy_notes` validates wire timing, retry identity and the
  closed resolution reason. `ProxyObservations` counts typed samples before
  admission. `observe_proxy` emits one bounded `proxy_lookup` metric at that
  request boundary, including for a request later queued, refused or cancelled.
  The `request_admitted` event does not repeat those proxy fields. A failed
  metric send cannot delay admission. This observation is independent of shim
  selection and outcome recording. It adds no network exchange. The values are
  untrusted observations and never inform admission or cache policy.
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

- The outcome store format becomes version 6. The row shape is unchanged; the
  version marks that `outcome_attribution` may be `request` and that
  `outcome_reason` may be `shim_unreported` or `exit_unknown`. A reader at
  version 5 refuses a version 6 header as `version_mismatch` before reading any
  row, instead of reporting the first new row `corrupt`. A restart settles an
  older active file before the first append, as ADR 011 D5 specifies, and the
  encoder refuses to write a `request` row into an older document.
- Versions 1 to 5 stay readable and decode unchanged. No historical row is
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

## Follow-up

- Record the production label share after the release and the version bump
  on the release pull request.
- A later change may resolve a rustup proxy without running it if its cost
  matters.
- The kache backend needs its own evidence source behind the observation port
  and is out of scope.

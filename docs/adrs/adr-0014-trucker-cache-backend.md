# Architectural decision record (ADR) 014: Trucker as an in-scope cache backend

## Status

Accepted. Admitted compilations may be composed with Trucker instead of sccache
or kache, selected by `cache_mode = "trucker"`. Trucker runs the compiler
itself, as a child of the wrapper inside the admitted scope, so a Trucker group
returns its token only when its scope empties and never enters `SERVER_DRAIN`,
the start-up quiesce or the recovery transaction. The supervisor owns no
Trucker service.

This record extends the backend seam of
[ADR 006](adr-0006-kache-cache-backend.md) to a second in-scope backend. It
answers [#80][issue-80] and records the process-placement evidence the in-scope
claim rests on.

## Date

2026-11-29.

## Context and problem statement

buildlimits admits a compiler group into its own transient systemd scope under
`buildlimits-compilers.slice` and holds one token for it. With sccache the
cache miss runs in the managed server, outside the scope, so the token waits in
`SERVER_DRAIN` until the server is accounted for. kache runs the compiler as a
child of the wrapper inside the scope, so an empty scope is the proof itself
and the token returns at once. Trucker has the second process model, with two
new details: it has no daemon at all, and it starts background helpers that
inherit the wrapper's control group.

Trucker's invocation is `trucker <compiler> <args…>`. It runs the supplied
compiler directly, appending its own `--remap-path-prefix` arguments. Its store
is `$XDG_CACHE_HOME/trucker`, or `$HOME/.cache/trucker` when that variable is
unset; the inspected release has no `TRUCKER_CACHE_DIR` or `TRUCKER_DIR`
setting. `TRUCKER_CACHE_SIZE` caps the store. Caching requires Rust and Cargo
1.100 or later; an older compiler runs untouched. The store and the target
directory must share a filesystem; Trucker compiles uncached and says so when
they do not. XFS and Btrfs share restored files by reflink; ext4 uses verified
copies.

The inspected release exposes neither a version command nor a JSON statistics
document. `trucker stats` prints human-readable totals and reads the whole
store log. Health therefore cannot be a statistics probe, and support is pinned
to a release rather than to a semver range.

## Decision Drivers

- A Trucker group must return its token only when the complete scope empties,
  including any helper the wrapper started.
- The supervisor must not take ownership of a daemon: Trucker has none.
- Admission must remain the only place that limits compile concurrency.
- Health must stay bounded and safe to call on every admission cycle.
- The store health checks must be the store every group writes.
- The difference between backends must be a capability, not a string
  comparison scattered through the supervisor.
- The in-scope claim must be measured, not inferred from a README.

## Requirements

### Functional requirements

- `cache_mode` accepts `trucker`. Writing another backend's keys while
  Trucker is selected is a configuration error.
- Composition is `trucker <compiler> <args…>`, preserving a workspace wrapper:
  `trucker <wrapper> <rustc> <args…>`. A caller's own leading `trucker`,
  `kache` or `sccache` layer is stripped first, so switching modes never leaves
  another cache nested.
- A Trucker group returns its token when its scope empties and never enters
  `SERVER_DRAIN`, quiesce or recovery.
- The scope includes Trucker's background helpers. They inherit the wrapper's
  control group, so the scope is not empty while one runs.
- If Trucker is unusable at admission, the compile runs directly and says so
  on standard error, in the same shape as the sccache and kache fallbacks.
- Rustdoc stays `cacheable=False`, and the allow-listed rustc queries exempted
  under [#27][issue-27] still run directly rather than through Trucker.
- Status says `caching through trucker` or
  `trucker unavailable, compiling directly`. Metrics keep `cache_path` and add
  `cache_backend = "trucker"`.
- Cache-outcome recording remains unsupported in Trucker mode. The existing
  `cache_outcomes = "record"` rule requires sccache and therefore refuses a
  Trucker document.

### Technical requirements

- `Trucker` implements `CacheBackend` and not `DetachedCacheBackend`: it has
  composition, health and `fallback_notice`, and its absence from the detached
  lifecycle is the type-level statement that it has no managed service.
- Health resolves the configured executable, checks the store under the
  resolved cache home, and runs a bounded usage probe. It never runs `gc`,
  `stats` or a version command.
- The cache home and the executable are resolved once and used by both health
  and composition, so the file that was probed is the file the group runs and
  the store that was checked is the store the group writes.
- No Trucker group carries `SCCACHE_*` or `KACHE_*` variables. `TRUCKER_*`
  settings, including `TRUCKER_CACHE_SIZE`, are forwarded unchanged.

## Options considered

### Option A: treat Trucker as a detached backend

Reuse `SERVER_DRAIN`, quiesce and recovery because Trucker starts helpers.
Rejected: the helpers are descendants of the wrapper in the group's control
group, and the supervisor owns no service to stop, start or account for. A
detached lifecycle would hold tokens for work that cannot escape and would
offer recovery of a service that does not exist.

### Option B: give the supervisor a Trucker service

Install a Trucker daemon unit, as sccache has. Rejected: Trucker has no daemon.
The wrapper and its helpers are the cache.

### Option C: health runs `trucker stats`

Ask Trucker for its statistics and parse the answer. Rejected: the inspected
dispatch provides no `stats --json`, and `trucker stats` reads the whole log. A
health probe that scans the store on every admission cycle is neither bounded
nor cheap.

### Option D: health runs `trucker gc --if-idle`

Use the collection command as a liveness probe. Rejected: it performs
collection, which is exactly the work health must not start.

### Option E: resolve the store from `TRUCKER_CACHE_DIR`

Name a dedicated store variable. Rejected: the inspected release defines no
such variable. The only supported interface is the XDG cache home, so the
configuration names that home and documents its effect on the compiler and its
children.

### Option F: keep each group's own XDG cache home

Let the requesting build's environment decide the store. Rejected: health runs
in the supervisor's environment and a group inherits the build's, so the probe
could verify one store while builds filled another. The supervisor resolves the
home once and pins it into every group.

## Decision outcome

### The capability

Trucker is an **in-scope** backend. A cache miss's compiler is a child of the
wrapper, and both are in the group's control group. The automatic collection
helper is started in a new Unix process group but not a new control group; the
restoration read-ahead helper is a plain child. Neither launch explicitly moves
the helper out of the inherited cgroup. The scope therefore cannot empty while
a helper runs, and a token returned for an empty scope covers every process the
group started.

That guarantee covers helpers launched by the admitted wrapper. Trucker also
installs stand-ins for eligible third-party build scripts. Cargo runs a
stand-in later as its own child, outside the compiler group, and a stand-in
that misses may start a collection helper in Cargo's control group. That helper
carries no admitted compilation, no compiler token covers it, and it belongs to
the process tree of the build that started Cargo rather than to the compiler
group whose store it collects. It may therefore outlive that group. The
containment claim is limited to the wrapper's own helpers.

`CacheBackend` states the distinction as `may_start_unowned_daemon`: true for
kache, whose client can fork `kache-engine daemon run` inside a group, and
false for Trucker, sccache and direct. `kache_guard.guarded` reads that
capability instead of the backend's name, so an in-scope backend cannot be
mistaken for the one that can leave a daemon outside the scope.

The supervisor terminates a group's remaining processes when its leader exits,
as it does for every group. That termination is what bounds a helper's life
after a normal completion: a collection that is still running when the wrapper
exits may be ended by the group's own termination. Automatic collection is
therefore opportunistic under admission. An operator who needs the store cap
enforced should run `trucker gc` from a timer; host provisioning owns that
choice. Trucker selects the store from its own environment, not from
`supervisor.toml`, so the timer must set `XDG_CACHE_HOME` to the same home the
supervisor resolved -- the configured `trucker_cache_home`, or the supervisor's
`$XDG_CACHE_HOME`/`$HOME/.cache` when that key is unset -- and
`TRUCKER_CACHE_SIZE` to the same cap the builds use, when they set one. The
token is still held until the scope is verified empty, so the termination does
not make the accounting early.

### Composition

The effective chain is:

```text
Cargo → build-limits-rustc → admitted scope → trucker → compiler
```

Trucker appends its own `--remap-path-prefix` arguments. buildlimits adds no
compiler defaults, drops none of Cargo's target, profile, linker or nightly
arguments, and preserves the compiler path, working directory, standard
streams, jobserver descriptors and relevant environment.

A workspace wrapper stays in place. Clippy's `clippy-driver <rustc>` chain and
Dylint's driver chain are passed through as Trucker's compiler and arguments;
Trucker runs `<wrapper> -vV` to establish the version it caches under. When a
wrapper does not answer that probe with a supported release, Trucker compiles
through the chain uncached, which is the correct execution.

### Configuration

| Key                  | Modes   | Meaning                                                    |
| -------------------- | ------- | ---------------------------------------------------------- |
| `cache_mode`         | all     | `sccache`, `kache`, `trucker` or `direct`                  |
| `trucker_executable` | trucker | The Trucker client; resolved once on the supervisor's PATH |
| `trucker_cache_home` | trucker | The XDG cache home; the store is `<home>/trucker`          |

_Table 1: Trucker configuration._

`trucker_cache_home` is optional. When it is unset, the supervisor resolves its
own `$XDG_CACHE_HOME`, or `$HOME/.cache`, and pins that value into every group
as `XDG_CACHE_HOME`. When it is written it must be absolute, because the
supervisor and a group can have different working directories and a relative
value would name different stores. Setting `XDG_CACHE_HOME` for a compiler also
changes where the compiler and its children keep caches of their own; a host
that shares one cache home across tools should account for that.

`TRUCKER_CACHE_SIZE` is forwarded from the requesting build unchanged. It is
Trucker's documented cap, and buildlimits does not reinterpret it.

### Health and fallback

Health has three parts:

1. The configured executable resolves and is executable.
2. The store under the resolved cache home can be created or written.
3. The client answers its bounded usage path: no arguments, status 2, and the
   supported usage text on standard error.

The third part proves that the configured file runs and presents the command
surface this backend was written against. It does not identify a release: the
inspected dispatch has no version command, so the check pins the release
binary's SHA-256 in the host check instead. The probe runs without Trucker's
internal `TRUCKER_READ` and `TRUCKER_LINKER` variables, so a leaked helper
variable cannot turn the probe into a reader or a linker.

Health never runs `gc` or `stats`, and never scans the store. A failing check
makes the group compile directly with
`trucker is unavailable; compiling without the cache` on standard error and
`direct_fallback` as its `cache_path`. A compiler failure is never retried
through another path.

A failed check raises `TruckerHealthError` with one bounded stage:
`client_unresolved`, `store_unresolved`, `store_unwritable`, `usage_mismatch`,
`probe_timeout` or `probe_failed`. The supervisor's ordinary cache-fault path
journals `<stage>; compiling directly`, so the fallback reason is visible
without reading free-form probe output.

### Status, metrics and journal

| Surface           | Trucker                                   | direct               |
| ----------------- | ----------------------------------------- | -------------------- |
| Status summary    | `caching through trucker`                 | `compiling directly` |
| Unavailable text  | `trucker unavailable, compiling directly` | not shown            |
| `cache_path`      | `cached`, `direct_fallback`, `direct`     | `direct`             |
| `cache_backend`   | `trucker`                                 | `direct`             |
| Detached events   | not emitted                               | not emitted          |
| Recovery guidance | never shown                               | never shown          |

_Table 2: Backend-named surfaces._

`cache_path` keeps its meaning as an execution path. `cached` says the group
ran through Trucker; it does not say Trucker served a hit. The store log is
Trucker's own evidence, and buildlimits does not interpret it as a
per-invocation label.

Cache-outcome recording is unsupported for Trucker. The existing configuration
rule refuses `cache_outcomes = "record"` unless `cache_mode = "sccache"`, so a
Trucker document cannot enable an observer that does not exist. A future
observer must produce per-invocation evidence with backend identity and timing
provenance, coordinating with [#68][issue-68], [#69][issue-69] and
[ADR 007](adr-0007-cache-outcome-observation-port.md).

## On-host verification

Measured on 2026-11-29 on `rohga.df12.net` (Rocky 10, ext4, `rustc 1.100.0`,
Trucker 1.0.1 release binary). The inspected source revision is
`e181e226fb49b82af9270f9785fe194efd4115ba`.

Binaries:

```plaintext
x86_64  trucker  696957e54148cf518c599663fc68e665951a3341f0b97d486b7e81aebb66a397
aarch64 trucker  9c23647dac03d525cfdca351232d199ea74b18197ea9dd96f5ef02ce174638ef
```

### A cached miss and its helper

A real `rustc` compile of a Cargo-shaped library request ran as Trucker's
argument inside a transient `systemd-run --user --scope`. The store was
`$XDG_CACHE_HOME/trucker`; the target directory was on the same filesystem.

```plaintext
scope      buildlimits-trucker-467525687.scope
wrapper    pid 185611  exe trucker  cgroup .../buildlimits-trucker-467525687.scope
compiler   pid 185732  ppid 185611  cgroup .../buildlimits-trucker-467525687.scope
gc helper  a trucker gc --if-idle process observed in the same scope
store log  fixture 2457 miss
           - 1 gc 0 0 10515 0
```

The compiler's parent is the wrapper and both share the scope. The automatic
collection helper starts in its own Unix process group and still shares the
scope. A warm replay ran no compiler and the store recorded `hit`;
`trucker stats` printed human-readable totals (`1 hit`, `1 miss`), not JSON.

### Cancellation

Killing the scope's control group ended the wrapper and the compiler together;
no process survived. The same operation is the supervisor's escalation and
cancellation path.

### Restart

Killing the `systemd-run` client left the compiler running in the scope. The
supervisor's start-up helper, `buildlimits.startup.drain_slice`, found the
supervisor-shaped scope, returned one survivor, and emptied it. This is the
path a new supervisor takes after a crash.

### Automated checks

`tests/test_trucker_real_binary.py` reproduces placement, the collection
helper, cancellation, the restart drain and a signalled compiler against the
pinned release. `tests/test_trucker_linter_real_binary.py` runs Clippy's
`clippy-driver` workspace wrapper through Trucker: a cold miss, a cached hit
that replays the lint diagnostic, and a denied lint that fails once without a
retry. `tests/test_trucker_dylint_real_binary.py` runs Dylint's driver chain
through the supervisor and Trucker when a prebuilt lint library and local
rust-clippy checkout are supplied; its git-worktree fixture exercises the
admitted uncached path and compares a direct build.
`tests/test_trucker_read_ahead_real_binary.py` is the portable clone-capable
check: it requires `TRUCKER_REFLINK_DIR`, verifies that the directory really
supports reflinks, and skips on this ext4 host.
`tests/test_trucker_worktree_restore.py` runs Cargo through
`build-limits-rustc` and the supervisor, then builds a cold crate, restores it
in a fresh git worktree, edits the fresh worktree, diverges in the original
one, and compares every source state with a direct build. These are opt-in
through `make test-trucker-host`.

## Known risks and limitations

- **Health does not identify a release.** The inspected Trucker has no version
  command. The host check pins the published binary hashes; provisioning must
  install that release. A different binary with the same usage text is accepted
  by health.
- **Automatic collection can be interrupted.** A collection helper still
  running when the wrapper exits is a member of a group whose leader has
  exited; the supervisor's ordinary termination may end it. The store cap is
  enforced only by collection that completes, so a host that depends on the cap
  should run `trucker gc` from a timer that sets `XDG_CACHE_HOME` to the
  supervisor's resolved cache home and `TRUCKER_CACHE_SIZE` to the intended cap.
- **Collection evicts while the filesystem is nearly full.** A collection
  removes the least recently used entries while less than a tenth of the
  store's filesystem is free, whatever the store's own size. On a host near
  full, a just-stored entry can be collected before the next build restores it.
  The worktree acceptance fixture holds Trucker's collection lock so it
  measures restore rather than host free space.
- **A cross-filesystem store compiles uncached.** Health cannot know a build's
  target directory. Trucker detects the mismatch per invocation, prints a
  notice and compiles through the compiler. This is upstream passthrough, not a
  buildlimits fallback, and it is not retried.
- **A compiler older than 1.100 compiles uncached.** Trucker prints its own
  notice. buildlimits does not probe the compiler version on the admission path.
- **A signalled compiler becomes exit status 1 on modelled compiles.** For a
  compile Trucker models and caches, Trucker 1.0.1 maps a compiler terminated
  by a signal to exit status 1 rather than propagating the signal. Untouched
  passthrough paths, such as an unsupported compiler, use `exec`, so their
  signal is preserved. On a restored incremental session Trucker may also retry
  a compiler that was signalled or exited 101; the retry's result replaces the
  initial one. All of this is upstream execution behaviour, not a buildlimits
  fallback. buildlimits preserves Trucker's final non-zero result and adds no
  retry, but it cannot recover the compiler's initial signal or result. The
  host check pins the single-invocation signal path through a direct scope and
  through the supervisor; a restored-session retry remains a source-inspected
  upstream behaviour that this host cannot inject deterministically.
- **`XDG_CACHE_HOME` is pinned.** It is the supported interface for the store,
  but it is also read by other tools. A build that keeps its own caches under
  that variable will use the supervisor's home.
- **ext4 does not reflink.** Restored files are verified copies, so a fresh
  worktree is as fast as the copy but takes its full size on disk.
- **The read-ahead helper is not exercised on ext4.** Trucker starts it only
  when the store uses clones. Source shows it is a plain child of the wrapper
  and inherits the same control group as the measured compiler and collection
  helper. `tests/test_trucker_read_ahead_real_binary.py` builds a large
  library, restores it after removing the target directory, and records every
  ``TRUCKER_READ`` process's control group; it requires `TRUCKER_REFLINK_DIR`
  and skips here because the host has no clone-capable filesystem or a way to
  mount one.
- **Dylint needs host-supplied prerequisites.** Dylint execution is measured
  through the supervisor and Trucker with a prebuilt lint library and a local
  rust-clippy checkout (``DYLINT_LIBRARY_PATH`` and ``DYLINT_CLIPPY_REPO``).
  The fixture is a real git repository with a fresh worktree. Trucker attempts
  a key and refuses every cold, warm and fresh-worktree compile as
  ``passthrough unkeyed-input``, because the driver reads inputs the key does
  not cover; admitted uncached execution is therefore the supported path. The
  lint diagnostics, a denied lint's failure and a direct build all agree.
  `tests/test_trucker_dylint_real_binary.py` skips when those prerequisites are
  absent, as does the existing Dylint host acceptance.

## Goals and non-goals

- Goals:
  - Admit Trucker without weakening token conservation or scope containment.
  - Keep sccache and kache behaviour unchanged.
  - Record the store, health, fallback and version contract.
- Non-goals:
  - Provisioning Trucker, choosing its filesystem or installing a collection
    timer. That belongs to dev-env-rocky.
  - Per-invocation cache-outcome observation for Trucker.
  - Trucker's remote stores or non-Rust toolchains.

## Migration plan

1. **Record the decision.** This document, indexed from
   [Documentation contents](../contents.md).
2. **Add the backend.** Configuration, mode row, composition root, caller
   cache-layer stripping, health, metrics vocabulary and status wording.
3. **Test.** Unit composition and health suites, in-scope admission properties
   for both in-scope modes, a fake-Trucker systemd scenario with a helper that
   outlives its wrapper, and the pinned real-binary checks.
4. **Document.** README, users' guide, developers' guide, repository layout,
   ADR 002's cache note and the RFC pointers.
5. **Verify.** The repository gates and `make test-trucker-host`.

## Architectural rationale

Trucker is another adapter on the existing driven port. It has composition,
health and a fallback notice, and its absence from `DetachedCacheBackend` is
what keeps the drain, quiesce and recovery paths unreachable for it. The
supervisor learns only `in_scope_work = True`; no admission code compares a
mode string.

The store and health policies come from the same principle as ADR 006:
buildlimits owns admission and the processes an admitted group starts, and it
owns nothing else. Pinning the cache home is how health and composition agree
without a daemon to ask, and the bounded usage probe is the most a release
without a version command can safely answer.

[issue-27]: https://github.com/leynos/buildlimits/issues/27
[issue-68]: https://github.com/leynos/buildlimits/issues/68
[issue-69]: https://github.com/leynos/buildlimits/issues/69
[issue-80]: https://github.com/leynos/buildlimits/issues/80

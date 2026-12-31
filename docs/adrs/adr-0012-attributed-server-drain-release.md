# Architectural decision record (ADR) 012: attributed server-drain release

## Status

Proposed. The decision is implemented on the issue #84 branch; accept this
record when that work merges. It relaxes the release rule stated by
[RFC 0001](../rfcs/rfc-0001-fizzbee-model-of-admission-and-recovery.md) and
refines the detached-backend lifecycle in
[ADR 006](adr-0006-kache-cache-backend.md). The stopped-and-empty proof itself
is unchanged and remains the transaction's accounting evidence.

## Date

2026-11-29.

## Context and problem statement

A cached compiler group can empty while the managed sccache server is still
compiling for it. Admission holds the group's token in `SERVER_DRAIN` so the
work stays covered. Before this decision the only release was
`ManagedSccache.accounted_drain`, which refuses every live service, so a
`SERVER_DRAIN` token waited for a stop even when its compilation had finished
seconds after the client died.

The rule only releases a token when the number of visible compiler trees fits
within the remaining server-drain tokens:

```text
released = max(0, len(draining) - active_compiles)
```

On a busy host every other slot is filled with cached work, so
`active_compiles` is at least `len(draining)` whenever the supervisor looks.
The token therefore stays held until either the whole server goes idle, which a
queue prevents, or the starvation trigger acts at
`RECOVERY_STALE_DRAIN_SECONDS`.

[Issue #84](https://github.com/leynos/buildlimits/issues/84) measured the
result on `rohga.df12.net`: 48 recovery episodes in the roughly two days the
journal retained, a median stall of 114.5 s and a longest of 968 s, and up to
175 requests queued behind the held token(s). Every episode ended by stopping
and restarting `buildlimits-sccache.service`, which opened a window in which
admitted compilations ran without the cache. The cache itself was healthy
(87.6% Rust hits at the time of the report); the cost was the stall and the
restart, not a cold store.

The trigger's prompt proof requires zero visible roots with nothing cached
moving. Under load the two never coincide, so recovery is opened by the
staleness proof, a fallback that under normal agent load had become the
routine. The behaviour is safe but spends a slot and a service restart to
reclaim work that has usually already finished.

### What the server can and cannot report

sccache 0.14.0 exposes no per-request handle to a supervisor. The client sends
a compile request over its Unix socket; `start_compile_task` accepts it and
spawns an independent task on the server's runtime. A client that is killed
does not cancel that task, and closing the socket does not either. The server
runs the compiler as a direct child of `buildlimits-sccache.service`, so the
work appears in the unit's control group as a compiler-root tree. There is no
cancellation RPC, and signalling the server's control group would kill every
other group's compilation as well.

The supervisor can therefore observe _how many_ trees the server runs, and
nothing about _which group_ owns each. It also cannot see a request in the
interval between acceptance and the compiler process appearing, during which
the server is hashing arguments and looking up the cache. The stopped-and-empty
proof exists to account for exactly that invisible interval.

## Decision drivers

- Return a draining token as soon as the work it covers is no longer visible,
  without waiting for the whole server to become idle.
- Do not stop or restart a healthy managed cache under ordinary agent load.
- Keep recovery available as a bounded fallback for work that never finishes
  or cannot be measured.
- Preserve token conservation: held tokens still cover the server's visible
  work, and a token returns exactly once.
- Keep the strict stopped-and-empty accounting where a stop is already being
  taken; do not weaken a safety proof to win a scheduling improvement.
- Do not depend on an sccache protocol or a new external tool.
- Keep the journal able to explain both why a token was withheld and when it
  returned.

## Requirements

### Functional requirements

- A `SERVER_DRAIN` token returns within seconds once the visible compiler trees
  fit within what the other cached groups can cover, without a cache stop.
- A `SERVER_DRAIN` token stays held while visible work exceeds that capacity.
  The server cannot attribute a tree to a group, so this is a capacity rule,
  not a per-group proof that a particular compilation has finished.
- The recovery transaction still verifies the service stopped and empty before
  it clears the restart barrier.
- Start-up still requires the strict stopped-and-empty accounting.
- Status and the journal name the visible work that keeps a token held.

### Technical requirements

- The release rule is a pure decision over the admission state and one
  adapter reading.
- The reading distinguishes a live service with a countable tree set from a
  verified stopped-and-empty service, and refuses a stopped-populated or
  unreadable service.
- Exactly one layer owns the count: the detached adapter. Admission never
  parses a mode string or reads a process table.
- The admission core stays within the repository's module and complexity
  ceilings.

## Options considered

### Option A: attribute visible work by capacity

Read the live server's visible compiler-root trees. Every cached group still
running or draining may own one tree; only trees beyond that many groups must
belong to a group whose scope has already emptied. Release the corresponding
number of server-drain tokens, oldest first.

Chosen. It uses only what the supervisor owns, needs no sccache cooperation,
and makes the common case (the orphan's compilation ends while other groups
keep compiling) return the token in one poll interval.

### Option B: cancel the orphaned compilation at the source

When the supervisor terminates a cancelled or signalled group, also cancel the
server-side compilation it started.

Rejected for now. sccache 0.14.0 has no per-request cancellation, and a client
disconnect does not stop `start_compile_task`. Upstream sccache work in this
area (issue #2874, PR #3047) replaces the server's internal jobserver pool when
a compiler dies holding its tokens; it does not give a client a handle on
another client's compilation. Cancelling through the server's control group
would interrupt unrelated groups. If sccache later exposes a per-request cancel
or the supervisor gains a safe way to identify a request, a follow-up can add
it as an additional release path; this decision does not preclude that.

### Option C: shorten the staleness bound or skip the restart

Act sooner at 300 s, or avoid a full restart when only one token is retained.

Rejected as the primary fix. It still stops a healthy service to reclaim work
that has usually already finished, and it leaves the uncached window. The
staleness proof and the restart remain the fallback for a compilation that
never finishes; lowering the bound would only make the fallback more frequent.

### Option D: adopt an in-scope cache

kache runs a miss inside the group's scope and never needs server drain.
[dev-env-rocky#339](https://github.com/leynos/dev-env-rocky/issues/339) tracks
adopting it. That is an alternative backend, not a fix for sccache mode, and it
does not help hosts that continue to use sccache.

| Topic                    | A: attribution | B: cancel at source | C: shorter staleness |
| ------------------------ | -------------- | ------------------- | -------------------- |
| Needs sccache support    | No             | Yes                 | No                   |
| Stops a healthy cache    | No             | No                  | Yes                  |
| Returns a token in       | seconds        | immediately         | 300 s or less        |
| Covers an invisible wait | No             | Exactly             | Conservatively       |

_Table 1: Comparison of the considered release mechanisms._

## Decision outcome / proposed direction

A detached backend reports a `DrainObservation`: the visible compiler-root
trees, and whether the service is verified stopped and empty. A live service
answers with its tree count instead of refusing; a stopped service must still
pass the strict empty-cgroup proof; a stopped-populated service, an absent
manager or an unreadable process tree are faults that retain every token.

`server_drain.drain_decision` selects the groups with

```text
released = max(0, len(draining) - max(0, active_compiles - other_owners))
```

and `Admission.release_drained` releases exactly those groups, oldest first,
where `other_owners` counts cached `RUNNING` groups and cached `DRAINING`
groups whose ending may have orphaned work. A clean draining exit proves its
compilation finished and covers nothing. Equivalently, it compares
`active_compiles` with the groups that can still own work and releases at most
one token per group that cannot. Uncached groups cover nothing. The clamped
count means a server carrying more trees than every cached owner and draining
token together can explain retains every token; extra clients below that
threshold are still absorbed by the owners.

`server_drain.release_drained_tokens` polls the observation once a second while
a token waits. The poll is split into the read-only `drain_decision` and the
command that applies it, with the mutable drain bookkeeping in
`ServerWatch.drain`. A successful reading that still leaves tokens held records
a live-work fault whose text names the root and owner counts; the automatic
recovery trigger reads that fault and the retained age exactly as before. A
release journals the observed roots, owners and count, and emits
`server_drain_released`. A failed reading keeps the existing manager and
stopped-populated classifications and their guidance.

A reading that returns every retained token also restarts the retained-drain
age, so a drain that arrives before the next idle observation starts its own
stale proof instead of inheriting the released set's age.

Attribution can also empty the ledger after an automatic transaction has opened
but before its stop is issued. The release clears the live-work fault whose
root count the stop waits on, so the transaction would otherwise wait for
evidence that can no longer be produced. `CacheRecovery.premise_lapsed` detects
the empty set in `quiescing` or `stopping`, and `recovery_abandon.retire`
clears the barrier, queues a start (a no-op while the unit still runs),
releases the recovery hold and finishes the transaction without stopping a
cache that no longer owes a token. The strict proof is not taken for that
episode because no token remains for it to cover, and the journal records the
retirement. A barrier that cannot be cleared or a start the manager refuses is
retried with the transaction's bounded backoff; at the same failure limit the
transaction ends with one `recovery_failures` record and the fault visible in
status, rather than renewing its hold for ever.

The recovery transaction's accounting phase no longer treats a zero token count
as sufficient. It calls `ManagedSccache.accounted_drain` itself and advances
only on the verified stopped-and-empty proof, so attribution can empty the
token ledger before the stop completes without weakening the transaction.
Start-up, the quiesce path and the strict accounting check are unchanged.

The staleness trigger and the roots deadline remain. Under the new rule they
fire only when work is visible beyond every cached group that could own it, for
example a compilation that hangs inside the server, or when the count cannot be
read at all. Because a reading returns the oldest tokens first, a partial
release restarts the retained-drain age for the groups that remain: the trigger
cannot identify which token the reading returned, so it never credits a newer
drain with a released group's age.

The opt-in systemd acceptance suite (`BUILD_LIMITS_HOST_ACCEPTANCE=1`)
exercises both outcomes against a real user manager: two cancelled pre-spawn
requesters return their tokens by attribution, and a cancelled requester whose
blocked compiler remains visible is released only by the verified recovery
transaction.

The starved-policy transaction, including the roots deadline and the pre-stop
retirement, is covered at the machine level by
`tests/test_recovery_stale_drain.py`, `tests/test_recovery_roots_deadline.py`
and `tests/test_cache_recovery_abandon.py`. Those tests drive the production
poll order and a hand-driven clock, which the systemd fixture cannot do without
waiting out the 300-second stale limit; the systemd suite keeps the end-to-end
attribution and recovery mechanics.

## Goals and non-goals

- Goals:
  - Reclaim a token once its orphaned work is no longer visible, in seconds.
  - Keep the strict proof for stops and start-up.
  - Make the release rule pure, testable and documented.
- Non-goals:
  - Per-request attribution inside sccache.
  - Cancelling server-side compilations.
  - Changing the capacity, recovery thresholds or the recovery phases.
  - Proving that an accepted-but-not-yet-visible request cannot exist.

## Migration plan

No configuration change and no operator action are required. The supervisor
releases tokens under the new rule after an upgrade; a cache restart during the
upgrade is not needed. The status field `drain_fault` may now carry the
attribution wording
(`retained detached work: N visible compiler root(s) in the
live sccache server, beyond the M cached group(s) that may own them`)
instead of the old `visible compiler roots=N; operator accounting required`
line. The journal gains one release line per reclaimed set of tokens. Both are
diagnostic text, not a contract for automation; consumers should continue to
key on `drain_fault_kind`, `server_drain` and the recovery outlook.

## Known risks and limitations

- The rule deliberately treats a live reading as sufficient to release. A
  request that has been accepted but has not yet spawned its compiler is not
  visible; releasing on a zero or owner-covered reading can therefore return a
  token before that request starts, and the cache can run work admission no
  longer accounts for. The window is the server's argument hashing and cache
  lookup, and the server's own jobserver pool is far larger than admission
  capacity, so it does not queue admitted work behind its own limit. This is
  the trade-off issue #84 asks for: without a stop, the supervisor cannot prove
  that an accepted request will not start.
- The count attributes by capacity, not by identity. When a visible tree
  belongs to an ended group while an owner has no tree of its own, the reading
  cannot tell them apart and may return the ended group's token early. A
  replacement admitted into the freed slot can then start while the orphan and
  the owner both compile, so a spare slot does not make the release harmless.
  On a saturated host every owner normally has its own tree, which is the case
  the rule targets. The admission property test models every running cached
  group as owning a compile, so it does not explore this case. The addendum
  below closes the transient form of this case, in which the owner's compile
  appears within seconds, and leaves the sustained form documented here.
  `tests/test_server_release_properties.py` checks the release count,
  oldest-first order, monotonicity and coverage over a generated range, and the
  regression test in `tests/test_admission_server_drain.py` pins the
  saturated-host scene.
- A server shared with clients the supervisor did not admit can report more
  trees than the admitted groups and retained tokens together can explain. When
  the observed count reaches or exceeds `other_owners + len(draining)` the
  release count is zero and the rule falls back to the stop; a smaller number
  of extra trees below that threshold can still be absorbed by the owners.
- The coupling model in `models/admission/coupling` releases once nothing
  cached moves. That is its own coarse premise, not a transcription of the
  attribution rule and not an under-approximation of it: without a root count,
  the model can release where production retains a token for a visible root. It
  checks token conservation for the releases it takes, not release fidelity;
  the production rule is covered by the admission property test and the new
  regression tests.
- The rule cannot identify _which_ ended group a visible tree belongs to. It
  returns tokens in admission order, so a group whose work has finished may
  wait behind another group's still-running tree only when the totals require a
  token to stay held. Token conservation is unaffected; server-work coverage
  rests on the capacity assumption above.
- A transaction retired by attribution ends without the strict stopped-and-empty
  proof a stop would have taken. That is deliberate: the transaction's premise
  is a retained token, and none remains. A later drain that needs the proof
  starts its own transaction on a fresh age.

## Outstanding decisions

- Whether to add a cancellation path if a future sccache release exposes a
  per-request handle. sccache issue #2874 and PR #3047 are the upstream
  reference points.
- Whether live work should gain a dedicated metrics field. The existing
  `server_drain_released` record carries the released count and the admission
  gauges; no new label was needed for this decision.
- CrossHair is not used for `server_release.releasable`. The rule's domain is a
  heterogeneous group sequence whose `cached`, state and
  `may_orphan_server_work` fields determine ownership; the Hypothesis property
  in `tests/test_server_release_properties.py` generates that domain directly
  and checks the release count, order, monotonicity and coverage. A symbolic
  solver over dataclass sequences would need a bespoke completer and would not
  express the capacity invariant more directly.

## Architectural rationale

The change keeps the hexagonal boundary the rest of the supervisor uses. The
detached adapter owns the only reading of the outside world; the pure
`server_release` module owns the attribution rule; `server_drain` owns the
policy that journals and calls admission; and `recovery_account` owns the
transaction's strict proof. Admission receives a count and returns effects, as
it does for every other event, so the property test can search the new release
rule without processes or a manager.

The release rule is deliberately a capacity argument rather than a claim of
per-group knowledge. That is the strongest statement the server supports, and
the residual window is documented rather than hidden behind the word
"accounted". The stop remains the only proof that no accepted request can start
work, which is why the transaction and start-up still require it.

## Addendum: a surplus must settle before it releases (2026-12-07)

[Issue #104](https://github.com/leynos/buildlimits/issues/104) reported a
server-drain token returned while its group's orphaned compiler kept running.
The admission role's Molecule scenario starts one build, waits for its blocking
compiler to spawn in the server, kills the build, and only then starts the
next. Twice it ended with two compiler roots visible and one of two tokens held.

The visible count did not lag. `proc_trees.count_children` reads the server's
control group synchronously, and the fixture's compiler writes its own PID
marker, so the first build's orphan was visible before the build was killed.
The release came from the capacity rule itself. While the first group, `g1`,
waited in `SERVER_DRAIN`, the second, `g2`, had been admitted and its request
accepted by the server, but its compiler was still waiting to spawn. One
reading in that window saw one tree and one cached `RUNNING` owner, so `g2` was
credited with the orphan and `g1`'s token returned. A release is never
revisited, so when `g2`'s compiler appeared and `g2` was killed in turn, only
`g2`'s token remained to cover two trees. This is the second known risk above,
triggered by a gap that lasted less than a second.

### Decision

A live reading alone no longer returns a token. `server_release.settled`
returns a group that `releasable` selects only once every successful reading for
`RELEASE_SETTLE_SECONDS` (five seconds) has selected it;
`DrainState.settling_since` records, for each such group, when its unbroken run
of selections began. A reading that does not select a group ends its run, and a
failed reading ends every run, because an unknown load is not a low one. The
rule still releases the oldest selected groups first: a group still settling
holds back every newer group behind it. An older group that enters server drain
later starts its own settle period, so a newer group can wait longer than one
period.

A verified stopped-and-empty reading releases at once. That reading is the
strict proof that no accepted request can start work, so a settle period would
only delay `build-limits-recover` and the automatic transaction without adding
evidence.

The command compares consecutive selection sets through
`settlement_transitions.prepare_settlement`. The command prepares wording
through `drain_guidance` and delivers the report through
`settlement_reporting.record_settlement`. Each change produces one info line
and a `server_drain_settle` event through the existing journal and metrics
ports. The fixed increments `settle_started`, `settle_restarted` and
`settle_released` count groups entering a wait, losing evidence or leaving a
wait on release. Counting interrupted waits immediately avoids keeping group
identities after a failed reading. `settle_seconds` is the longest wait in that
batch, also recorded on `server_drain_released`. Unchanged readings add no
records. The pure selection rule has no telemetry dependency.

Both records carry the post-reading `settling` gauge and a fixed
`settle_reason`. The latter distinguishes lost selection from failed probes and
verified empty releases from elapsed waits. A verified release without a
previous wait needs no additional settlement event.

While held tokens are only settling, the drain command neither records a
retention nor clears a standing live-work fault. A query fault (manager or
stopped-populated) is cleared, because the successful reading has answered the
query that failed. Recording one would install a live-work fault with a root
count that may be zero, which is the starvation trigger's prompt proof and
would stop a cache that attribution is about to release from. Clearing one
would break the continuous live-work run that the staleness trigger measures,
so a count oscillating around the owners could postpone that fallback for ever.
A settling reading invalidates the previous root count, including during stop
retry backoff. It cannot establish zero roots or extend the visible-root grace.
Keeping the last classification preserves liveness: a surplus that holds
returns its token after the settle period, and a surplus that keeps breaking
leaves the live-work fault standing until the staleness trigger opens the
transaction, whose verified stop releases everything at once.

The period is a fixed constant, like the recovery thresholds, not an operator
setting. Five one-second readings comfortably cover a request accepted just
before a reading spawning its compiler, and an orphan that has really finished
still returns its token within seconds.

### Options rejected

- **Ignore readings taken soon after a group entered `SERVER_DRAIN`.** The
  misattributing reading need not be close to `g1`'s entry: what matters is when
  `g2`'s request was accepted, which the supervisor cannot see. A per-group
  entry margin would also leave a later, equally short gap unguarded.
- **Re-retain capacity when the count rises again.** A returned token may
  already have admitted another request, so re-retaining it would mean
  withholding a token that admission no longer owns, or refusing work already
  admitted. It would also turn a capacity argument into an identity claim the
  server cannot support.
- **Require a fixed number of consecutive readings instead of a duration.**
  Readings are skipped while a failed probe backs off, and the poll cadence
  belongs to the supervisor rather than to the rule, so a reading count would
  not bound the time the surplus must hold. The duration is measured on the
  injected monotonic clock.

### Consequences

- An ordinary attributed release now takes five seconds longer. The goal of
  returning a token within seconds, without a stop, still holds.
- The sustained form of the owner-absorption risk remains: a cached group that
  runs without a compile of its own for longer than the settle period, for
  example while a build script runs in its scope, can still absorb an orphan.
  Closing that needs per-request attribution inside the cache.
- The regression tests in `tests/test_server_drain_settle.py` replay the
  incident's reading sequence through the production command, and a Hypothesis
  property in `tests/test_server_release_properties.py` checks `settled`
  against an oracle that rescans the generated reading history.

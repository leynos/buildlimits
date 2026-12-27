# Architectural decision record (ADR) 017: priority admission for gating compiles

## Status

Proposed. The decision is implemented on the issue #109 branch; accept this
record when that work merges. It builds on the bounded-bypass design in
[RFC 0002 section 3B](../rfcs/rfc-0002-cache-hit-prediction.md) and the
queue-progress property L2 of
[RFC 0001](../rfcs/rfc-0001-fizzbee-model-of-admission-and-recovery.md). The
shipped behaviour is disabled by default.

## Date

2026-12-11.

## Context and problem statement

Admission is first-come, first-served across every compile on the host. On
`rohga` at 2026-12-10T00:20Z, `build-limits-status` showed four of four tokens
held and a set of requests each waiting about 280 seconds: `serde_derive`,
`synstructure`, `zerovec_derive`, `tracing_attributes`, the
`build_script_build` of `serde_json`, an `autocfg` probe and others. Cargo
cannot schedule any dependent of a proc-macro or build script until that unit
finishes, so a wait on `serde_derive` is paid again by everything that derives
`Serialize` in the build, although the compile itself takes a second or two.
Nested Cargo preparation on the host takes hours for this reason.

[Issue #109](https://github.com/leynos/buildlimits/issues/109) asks that such
dependency-gating units be admitted ahead of ordinary library compiles without
starving anything. [Issue #71](https://github.com/leynos/buildlimits/issues/71)
asks for the same mechanism for timed test builds and requires the two to be
designed together. RFC 0002 section 3B already designs the mechanism for
predicted cache hits: a preferred request may skip older requests while none of
them has been skipped K times.

## Decision drivers

- Every group keeps exactly one pool token (RFC 0002 Q1); predicted cache hits
  and gating units are never exempted from token accounting.
- No request may starve, with a bound that is provable rather than hoped for.
- Observation and recording must not influence admission.
- The admission core is pure and has no clock, and FizzBee has no notion of
  time, so the bound must be expressible without one.
- Adapter and supervisor can be different versions across a restart.
- The two follow-on consumers (#71 timed builds, RFC 0002 predicted hits) must
  be able to reuse the mechanism.

## Options considered

### Option A: bounded bypass by count (chosen)

`Admission.token_arrived` admits the oldest _preferred_ request unless some
request it would skip has already been bypassed K times; otherwise it admits
the head. Each skipped request's bypass count is incremented. With K equal to 0
the rule is first-in, first-out.

### Option B: priority that rises with waiting time

An ordinary request's priority rises with seconds waited. This matches the
issue's wording, but needs a clock inside the pure core, gives a bound in
seconds only if admissions occur at a known rate (a busy shared pool does not
guarantee one), and cannot be expressed in FizzBee, which has no time. It stays
possible later by injecting a clock into the same selection signature. Rejected
for this change.

### Option C: a separate gating lane or reserved slot

A reserved token for gating units changes which tokens a class may accept,
which interacts with the cache-recovery hold and the server-drain accounting,
and the issue itself says to decide it from measurement. Deferred as a
separate, later decision that needs its own model extension.

### Option D: classify in the adapter and send the class on the wire

This adds a protocol field that an older supervisor must ignore, and it puts
policy in the process that cannot see the queue. Rejected: the supervisor
already receives `argv`, `env` and `cwd`.

## Decision outcome

### Classification

When the supervisor accepts a `compile` request,
`buildlimits/priority_class.py` translates the compiler arguments, environment
and paths into immutable facts. `buildlimits/priority_policy.py` combines these
facts without reading compiler flags or paths. A request is _gating_ when any
rule holds, and _ordinary_ otherwise. The grammar is closed and fails closed: an
`@argfile` argument, a malformed flag or any shape not named below is ordinary.

1. `--crate-type` (or `--crate-type=`) names `proc-macro`, alone or in a
   comma-separated list.
2. `--crate-name` begins `build_script_` and `--crate-type` is `bin`. Cargo
   names every build-script crate this way and always compiles it as a binary,
   so no ordinary library satisfies both. An ordinary binary with that prefix
   also matches this heuristic. The issue asks to classify "by flags, not by
   crate names"; this rule reads a flag value, but never a specific crate's
   name.
3. The input is stdin (`-`) and every stated destination stays in the
   request's `OUT_DIR`: a single `--out-dir` resolving under it, a single `-o`
   naming a file under it or standard output (`-o -`), or both. This is the
   shape of autocfg-style probes, which compile a snippet from standard input
   into the build script's output directory, and of rustix-style feature
   probes, which discard the output with `-o -`. A stdin compile that states no
   destination, or one outside `OUT_DIR`, is ordinary. Check every explicit
   `--emit` path too. Without `--out-dir` or `-o`, each emission must name its
   own destination under `OUT_DIR` or use `-` for standard output.

Two things the issue lists cannot be classified and are out of scope. A build
script being _run_ is executed by Cargo directly and never reaches the rustc
wrapper, so admission cannot see it. A library that is only a build dependency
(`phf_codegen`, `phf_shared`) is compiled with the same flags as any library.

Classification is computed for every request regardless of the switch and is
recorded, so the baseline can be measured before the behaviour is enabled.

### Selection and the bound

`buildlimits/admission_selection.py` exports a pure function
`choose(queue, preferred, bypass, max_bypass)` returning the index to admit. Let
`first` be the index of the oldest preferred request. It returns `first` when
`first` is positive and every request ahead of it has a bypass count below
`max_bypass`, and 0 otherwise. `Priority.take` increments the bypass count of
every skipped request and removes the selected request. `Admission` retains
responsibility for token accounting, cache composition at token arrival
(`cached` and the explicit `cache_permitted` observation), cancellation and
shutdown. As [ADR 021](adr-0021-token-pools.md) describes, the shell samples
permission when it delivers a grant. Priority selection cannot override it.

The bound follows by induction. A request R's bypass count increases only when
a promotion skips R, and a promotion is refused once R's count reaches K, so R
is bypassed at most K times. After that the rule can only return an index at or
before R's, so R's position never grows. R is therefore admitted after at most
(its position on arrival) plus K admissions, which is RFC 0001's L2 under fair
token arrival. A preferred request is itself delayed only by an exhausted
ordinary request ahead of it, and only until that request is admitted.

### The switch

`admission_priority` takes `off` (the default) or `gating`;
`priority_max_bypass` (default 4, the value RFC 0002 proposes) is K. With
`off`, the supervisor sets `Priority.max_bypass` to 0 and the queue is
first-in, first-out as before. The model check passing is a precondition to
enabling the behaviour; the issue's measured acceptance on `rohga` is the
precondition to enabling it by default.

### Observation

`request_admitted` and `request_finished` gain a `priority_class` token
(`gating` or `ordinary`), a closed vocabulary with no identifiers. The report
splits queue wait percentiles by class, and the status document shows waiting
counts by class and each queued request's class. These are read-only consumers:
nothing in selection reads them.

## Goals and non-goals

### Goals

- Serve gating compiles ahead of older ordinary compiles, boundedly.
- Make the bound provable, tested by property and checked in FizzBee.
- Make the effect measurable, by class, before and after.

### Non-goals

- A general priority or weighting scheme, per-repository fairness or
  deadline-aware scheduling (the #71 out-of-scope list applies here too).
- Changing capacity, token accounting, cache composition, recovery or the wire
  protocol.
- The reserved slot, the timed class of #71 and the predicted-hit class of
  RFC 0002. They supply their own preferred flag to the same function.

## Known risks and limitations

- A build-dependency library cannot be classified by flags, so part of the 280
  second population in the incident is not helped. The measurement acceptance
  will say how much is.
- A misclassified request gains at most K bypasses over each ordinary request;
  the bound is the control.
- The bound is on admissions, not seconds. A very slow host admits slowly, so
  the wall-clock effect of K scales with the admission rate.

## Verification

- Hypothesis state machine and pure properties in
  `tests/test_admission_priority_properties.py`, with an oracle computed from
  the admission log alone.
- A third FizzBee model, `models/admission/priority`, asserts the bound (Q3)
  and queue progress (L2) and fails for the seeded fault that removes the
  bypass guard. See the developers' guide section on model checking.

### Why the existing models carry over to the priority policy

The coupling and transaction models were written for first-in, first-out
admission, so the claim that they still hold under priority is an argument, not
an assumption, and it rests on named assertions.

- **Selection preserves safety within the model bounds.** The coupling model's
  `head-free-selection` configuration lifts the tracked request's first-in,
  first-out guard (`TRACKED_FIFO = false`), so either request class may be
  granted at every token arrival, including ahead of the tracked request. Any
  deterministic selector chooses one of those grants. The two classes here mean
  cacheable and uncached. They are independent of priority. `TrackedBypassed`
  witnesses a grant across those classes.
- **Cancellation preserves the safety observations.** The model cannot
  cancel its tracked request while only requests of the opposite class remain
  behind it. Production can. To map any finite queue history within the
  environment bounds, keep every submission, cancellation and grant in order.
  Match each grant to the oldest unmatched submission, and each cancellation to
  the second oldest if present, otherwise the sole waiter. This matching always
  exists because each removal consumes one waiter. Assign each matched
  submission the cacheability of its grant. Cancelled and unmatched submissions
  can have either class. Both submission actions have the same queue limit, so
  these retrospective choices are legal. The tracked first submission is either
  granted first or cancelled alone. A cancellation behind it removes either a
  different class or one of at least two of its class, satisfying the
  cancellation guard. For example, cancelling the first cacheable request
  before granting the second uncached request maps to submitting uncached first
  and cancelling cacheable second.
- **What the mapping preserves.** At every step the total queue length and
  token demand agree. Each class count is non-negative by construction. Grants
  keep their cacheability and position relative to stops, so with the same
  group and manager events the running, draining and token counts agree. These
  facts cover S1 and S2, including both queue inequalities. This argument does
  not preserve request identities, individual class counts, waiting times or
  per-request progress. The transaction model reads only `queue_waiting`, so
  selection leaves its S2, L1, L3 and L4b unchanged within its own bounds.
- **Refusal evidence is limited.** `OperatorRequest` increments both refusal
  counters together on a manager fault. L4a holds by construction,
  independently of selection. Only the baseline requires `RefusalTaken`. The
  control supplies no independent test of the production refusal guard or
  faulty refusals.
- **`head-free-selection` runs with two tokens, not three.** At three tokens
  (136,732 states at 80 actions) its doubled-bound fixpoint comparison did not
  finish in the checker's 600-second limit, so truncation could not be ruled
  out. At two tokens it reaches 51,620 states and the comparison is stable
  (51,620 at both bounds). Two tokens suffice because the incident still
  retains one and leaves one free, so both classes compete for each freed
  token, which is all the selection argument needs; no property read the third.
  `ABNORMAL_LIMIT` stays at 2: lowering it would narrow the recovery coverage,
  and recovery is one of the properties this control carries over. Every other
  configuration keeps its bounds, and `head` still reaches 65,664 states.
- **Liveness does not carry over by refinement**, because a refinement may
  starve a class. `head-free-selection` claims safety only; its tracked request
  may be passed over for ever, which is why the guard exists for the liveness
  judgement. Progress of an ordinary request is proved separately by the
  priority model: L2 holds under the bypass bound Q3 and weak fairness of token
  arrival (F5) and group endings (F2), and the seeded faults that remove the
  bound break both.
- **What is not covered.** The priority model leaves out the cache and
  recovery, and the coupling model leaves out the order within a class, so no
  single run covers priority and the cache together. The argument above is what
  joins them. If the coupling model ever gains a guard that constrains which
  class is granted, `head-free-selection` must be re-read.

## References

- [RFC 0001: FizzBee model of admission and recovery](../rfcs/rfc-0001-fizzbee-model-of-admission-and-recovery.md)
- [RFC 0002: cache-hit prediction](../rfcs/rfc-0002-cache-hit-prediction.md),
  section 3B
- [ADR 008: model-check tooling outside the wheel](adr-0008-model-check-outside-the-wheel.md)
- [ExecPlan: issue-109-priority-admission](../execplans/issue-109-priority-admission.md)

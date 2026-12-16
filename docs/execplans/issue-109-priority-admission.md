# Admit proc-macros and build scripts ahead of ordinary compiles (#109)

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: REVIEW FOLLOW-UP IN PROGRESS; the opt-in rohga measurement remains an
operational follow-up. The implementation stays default-off.

Branch: `issue-109-priority-admission`

Roadmap item: none. The work follows
[issue #109](https://github.com/leynos/buildlimits/issues/109) and shares its
mechanism with [issue #71](https://github.com/leynos/buildlimits/issues/71).

## Purpose / big picture

`buildlimits` admits compiler invocations through a token pool: every compile
waits in one first-in, first-out queue until the supervisor holds a token for
it. On `rohga`, where the pool is always busy, a request for `serde_derive` (a
proc-macro, which Cargo must finish before it can compile anything that derives
`Serialize`) waited about 280 seconds behind ordinary library compiles,
although the compile itself takes a second or two. Cargo schedules no dependent
of a proc-macro or a build script until that unit finishes, so every such wait
is paid again by the whole dependency chain behind it.

After this change an operator can set `admission_priority = "gating"` in
`supervisor.toml`. The supervisor then classifies each compile request from its
own argument vector, and serves a waiting gating request (a proc-macro compile,
a build-script compile, or a build-script probe compile) ahead of older
ordinary requests, with a hard bound: no request is passed over by more than
`priority_max_bypass` later requests. With the setting absent or `off`, which
is the default, admission remains first-in, first-out. Metrics and status
report classes in both modes so a host can measure the baseline before enabling
priority.

Terms used throughout:

- A request is _gating_ when Cargo cannot schedule dependent units until it
  finishes: a rustc invocation that builds a proc-macro, a build script, or
  that probes the toolchain from inside a build script. Everything else is
  _ordinary_.
- A request's _bypass count_ is how many times a later-arriving request was
  admitted ahead of it. The _bypass bound_ K is `priority_max_bypass`.
- _Bounded bypass_ is the mechanism RFC 0002 section 3B already proposes for
  cache-hit prediction: a preferred request may skip ahead of older requests
  only while none of the skipped requests has been bypassed K times. This plan
  builds the shared selection primitive; #71 and the later prediction layer
  reuse it by supplying their own preferred class.

## Constraints

- Predicted cache hits are never exempted from token accounting, and neither is
  any gating request: every admitted group still holds exactly one pool token
  from launch until its accounted return (RFC 0002 invariant Q1).
- Prioritization must not starve an ordinary request. The bound is on
  admissions, not time: a request is bypassed at most K times (RFC 0002
  invariant Q3), proved by property test and model-checked in FizzBee.
- Recording and observation never influence admission. The only input to the
  queue-selection rule is the explicit `admission_priority` switch and the
  classification it consumes; metrics, status and the journal are read-only
  consumers.
- The behaviour ships behind `admission_priority`, default `off`. It is not
  enabled by default in this change, even though the model check passes: the
  issue's acceptance requires a measured improvement on `rohga` first.
- The wire protocol does not change. The supervisor classifies from the
  `argv`, `env` and `cwd` a `compile` request already carries, so adapter and
  supervisor versions can be mixed during a rolling restart.
- Composition with the cache is decided only by `cached` and
  `cache_allowed()` at token arrival (RFC 0002 invariant Q2); priority never
  makes a group cached or exempts it from a recovery hold.
- Metrics carry no identifiers: the new field is a closed two-token vocabulary
  (`gating`, `ordinary`).
- Python files stay within the 400-line Pylint ceiling; Markdown wraps at 80
  columns; spelling is en-GB-oxendict.
- Do not touch `rohga`, any live service, or other agents' worktrees. Do not
  comment on issues or pull requests.
- ExecPlan files are excluded from every size budget below.

## Tolerances (exception triggers)

Comparison base: `origin/main` at `746c8d8`. Count with
`git diff --numstat origin/main -- . ':!docs/execplans'`, classifying by
purpose. Each limit measures churn (additions plus deletions). No comparable
earlier plan exists for a queue-ordering change; the closest,
`cache-hit-prediction.md`, raised its code budget repeatedly, so these budgets
carry a one-third contingency over the survey estimate below.

- Files: more than 45 changed non-ExecPlan files, stop and escalate.
- Code (production, tests, model sources, Makefile): more than 1,400 lines.
  Survey: classifier about 140, selection about 80, admission wiring about 60,
  supervisor and metrics wiring about 120, config about 60, tests about 600,
  FizzBee model about 260.
- Configuration (`pyproject.toml`, workflow YAML, `configurations.toml`,
  `fizz.yaml`): more than 150 lines.
- Documentation (ADR, users' guide, developers' guide, contents index): more
  than 650 lines.
- Interface: a wire-protocol change, a new `Effect`, or a new `Admission`
  event method (which would enter the model-check inventory) needs escalation.
- Dependencies: none authorized.
- Architecture: any change to token accounting, cache composition, recovery or
  cancellation semantics needs escalation.
- Iterations: a red test that still fails after three fix attempts needs
  escalation.
- Ambiguity: a genuine open design question for the owner is reported, not
  guessed.

## Risks

- Risk: the classifier admits a request the issue did not intend, giving an
  adversarial or accidental stream a way to jump the queue. Severity: medium.
  Likelihood: low. Mitigation: classification is by closed, fail-closed flag
  grammars; the bypass bound caps the effect of any misclassification at K per
  ordinary request; the supervisor already admits only its own user
  (`SO_PEERCRED`).
- Risk: build-dependency libraries of a proc-macro (`phf_codegen`, `autocfg` as
  a library) are plain library compiles and cannot be told apart by flags.
  Severity: medium. Likelihood: certain. Mitigation: documented as outside this
  change; the issue's own measure (gating-unit wait) is judged on the classes
  the flags can name, and the ADR records the gap.
- Risk: a build script _run_ is a process Cargo executes directly and never
  passes through the rustc wrapper, so admission never sees it. Severity: low.
  Likelihood: certain. Mitigation: recorded in the ADR; only the build script's
  compile and its toolchain probes are classified.
- Risk: the FizzBee state space for a queue with ordering exceeds the memory
  tolerance that forced RFC 0001's H2 split. Severity: medium. Likelihood:
  medium. Mitigation: a dedicated third model directory, a queue limit of
  three, one token and K of two; run under the host's memory-capped gate slot.
- Risk: `config.py` and `admission.py` sit at the 400-line ceiling.
  Severity: low. Likelihood: certain. Mitigation: new settings and selection
  live in new modules; duplicated clear-down code in `admission.py` is folded
  into one helper.

## Progress

- [x] (2026-12-11 11:50Z) Reconnaissance: issues #109 and #71, RFC 0001,
  RFC 0002 section 3B, ADR 008, `admission.py`, the supervisor and metrics
  wiring, and the model-check tooling read.
- [x] (2026-12-11 11:55Z) FizzBee v0.5.4 installed by `make fizzbee` into the
  shared XDG cache; the repository already has `models/` and `modelcheck/`.
- [x] (2026-12-11) `EP-M1` ExecPlan and ADR 017 written and committed.
- [x] (2026-12-11) `EP-M2` the pure classifier
      (`buildlimits/priority_class.py`) with tests.
- [x] (2026-12-11) `EP-M3` the bounded-bypass selection in the admission core,
      behind a
  disabled-by-default field, with Hypothesis properties.
- [x] (2026-12-11) `EP-M4` configuration, supervisor wiring and per-class
      observation
  (journal field, report split, status counts).
- [x] (2026-12-11) `EP-M5` the FizzBee priority model, its drift and nightly
      wiring, and a
  recorded model-check run.
- [x] (2026-12-15 23:44Z) `EP-M6` documentation, gates and pull request #121.
- [x] (2026-12-16) `3842a5f` Check each explicit emission destination and
      reproduce the escaping-output regression.
- [x] (2026-12-16) `606f4a6` Link the plan and qualify FIFO migration.
- [x] (2026-12-16) `1396e80` Reject response files before pairing options.
- [x] (2026-12-16) `f4fc084` Distinguish compiler operands from stdin.
- [x] (2026-12-16) `d85b3ee` Narrow listener dependencies and exercise
      real launch order and report output.
- [x] (2026-12-16) `fdbafac` Separate policy from parsing and rerun every
      previously failing systemd case with a readable user journal.
- [x] (2026-12-16) Reject duplicate singletons before applying any rule.
      Six of nine regression cases failed at `978030f`. Update the repository
      tree to include the priority model.
- [x] (2026-12-16) Keep token demand and notifications in `Admission`,
      isolate lexical output checks and derive waiting counts from status rows.
- [x] (2026-12-16) Exercise benign flag permutations and verify the
      named-library negative case against a weakened classifier.
- [ ] (2026-12-16) Resolve PR review equilibrium and merge #121 with the default
      still `off`; the rohga measurement remains a separate operational
      follow-up.

## Surprises & discoveries

- Observation: RFC 0002 section 3B already specifies bounded bypass (K, bypass
  count, invariants Q1 to Q4, shadow mode), and RFC 0001's L2 is the queue
  progress property the issue's no-starvation requirement names. Evidence:
  `docs/rfcs/rfc-0002-cache-hit-prediction.md` lines 975 to 1060. Impact: this
  plan reuses that vocabulary and mechanism rather than inventing wall-clock
  ageing; see D1.
- Observation: the issue lists "a build script being run" as a class, but
  Cargo executes build scripts directly, not through `RUSTC_WRAPPER`. Evidence:
  the adapter is wired only as `RUSTC_WRAPPER` and `RUSTDOC`
  (`buildlimits/adapter.py`). Impact: the class is limited to compiles; see D4.

## Decision log

- D1. Decision: age by bypass count (bounded bypass, RFC 0002 section 3B), not
  by wall-clock waiting time. Rationale: the admission core is pure and has no
  clock; a count is exact, deterministic, expressible in FizzBee (which has no
  time) and gives the strongest provable bound (a request is admitted within
  its queue position plus K admissions). A wall-clock age gives a bound only if
  admissions occur at a known rate, which a busy shared pool does not
  guarantee. Wall-clock ageing remains possible later by injecting a clock; it
  would not change the selection signature. Rejected: priority that rises with
  seconds waiting. Date/Author: 2026-12-11, journeyman.
- D2. Decision: one preferred class with a single comparison rule, generic in
  its producer; no reserved slot. Rationale: #71's `timed` class and a future
  predicted-hit class are further producers of the same `preferred` flag, so
  the three share one selection function and one proof. The reserved slot (#71
  section 2, #109 section 3) is explicitly "decide from measurement", changes
  which tokens a class may _accept_ rather than which request _takes_ one, and
  so needs its own model extension; it is deferred, not rejected. Date/Author:
  2026-12-11, journeyman.
- D3. Decision: the supervisor classifies from the request it already holds;
  the wire and the adapter do not change. Rationale: `CompileRequest` carries
  `argv`, `env` and `cwd`, which is all the rules read. This avoids version
  skew between adapter and supervisor and keeps the classifier next to its only
  consumer. Rejected: classifying in the adapter and sending a field, which
  would add a wire field that old supervisors must ignore. Date/Author:
  2026-12-11, journeyman.
- D4. Decision: the gating class covers three compile shapes: `--crate-type`
  containing `proc-macro`; a `build_script_` crate name compiled as `bin`; and
  a stdin-input probe whose outputs are confined to the request's `OUT_DIR` or
  stdout. Everything else, including `@argfile` invocations, is ordinary.
  Rationale: each shape is decidable from the supplied flags and environment,
  fails closed, and matches what Cargo and autocfg emit. The issue asks to
  classify "only by flags, not by crate names"; the `build_script_` prefix is
  read from the `--crate-name` flag value and paired with `--crate-type bin`.
  This heuristic also classifies an ordinary binary with that prefix as gating.
  A library with that prefix alone remains ordinary. A running build script and
  build-dependency libraries cannot be seen (see Risks). A stdin probe is
  gating only when stdin is its sole input, `OUT_DIR` is known, at least one
  output destination is stated, and every destination is either stdout or
  lexically inside `OUT_DIR`. Explicit `--emit` destinations are checked
  alongside `--out-dir` and `-o`; one escaping output makes the whole request
  ordinary. Without a default destination, every `--emit` item must state its
  own destination. Unknown or malformed flags, argument files, missing
  operands, repeated singleton flags, ambiguous output defaults, and probes
  without a confined destination fail closed to ordinary. Paths are normalized
  against the supplied `cwd`; the classifier reads only the supplied `OUT_DIR`
  value and does not inspect the process environment or filesystem.
  Date/Author: 2026-12-16, review follow-up.
- D5. Decision: classification is always computed and recorded; only the
  selection rule is gated by the switch. Rationale: the issue requires a before
  and after comparison split by class. Recording with the switch off gives the
  baseline without any admission change, and recording cannot influence
  admission because the selection rule reads `max_bypass`, not the metric.
  Date/Author: 2026-12-11, journeyman.
- D6. Decision: ship the model-checked behaviour disabled by default.
  Rationale: the lead's brief and the issue's acceptance both require
  measurement on `rohga` before a default flip; the model check proves safety,
  not benefit. Date/Author: 2026-12-11, journeyman.
- D7. Decision: keep rustc syntax and lexical path handling in the classifier
  adapter, then pass immutable `CompileFacts` to `priority_policy.decide`. The
  policy owns only the combinations that yield `gating` or `ordinary`;
  admission selection remains independent of rustc and path details. This
  boundary responds to review while preserving the existing classification
  outcomes. Date/Author: 2026-12-16, review follow-up.

## Outcomes & retrospective

Delivered behind `admission_priority = "off"` (default). The classifier,
bounded-bypass selection, configuration, supervisor wiring, per-class
observation and all three FizzBee models landed; no wire change. A review
follow-up separates the compiler-independent `priority_policy` decision from
`priority_class.classify`, which remains responsible for translating request
arguments, `OUT_DIR` and lexical paths into facts. The model check holds S2, Q3
and L2 and reproduces both seeded faults (a finite Q3 counterexample and an L2
starvation lasso). Fixpoint state counts are stable (1632 and 248). The
Hypothesis machine checks the same bound against the real `Admission`, with a
seeded-fault test that must fail.

Outstanding: the acceptance measurement on `rohga` (queue wait of gating versus
ordinary compiles before and after enabling the switch) cannot be taken from
this branch and is recorded as the follow-up that decides a default flip. The
reserved slot (D2) and wall-clock ageing (D1) stay deferred.

Lessons: `config.py` and `admission.py` sat at the 400-line ceiling, so the
change needed a `supervisor_accept` extraction first, and a mode-key extraction
(`config_mode_keys` on main, which this branch adopted after rebasing); budget
for that on any further setting. The outcome-store writer tests are sensitive
to host load and failed intermittently here (see Artefacts).

## Context and orientation

Base revision `746c8d8` (`origin/main`). Relocate symbols with
`rg -n "<name>" buildlimits tests modelcheck models`.

- `buildlimits/admission.py` holds `Admission`, the pure state machine.
  `submit` appends a request id to `queue` (a `collections.deque`) and records
  `cacheable[request_id]`; `token_arrived` pops the head with `popleft`.
  `cancel`, `health_failed` and `_maybe_shutdown` drop waiting requests. The
  file is 396 lines against a 400-line ceiling.
- `buildlimits/supervisor.py` (`_accept`) calls `admission.submit` for each
  accepted request and constructs `Admission` at `Supervisor.__init__`.
- `buildlimits/protocol.py` defines `CompileRequest` (`argv`, `cwd`, `env`,
  `cacheable`, and others); `buildlimits/pending_request.py` holds `Pending`,
  the per-request lifecycle record the metrics read.
- `buildlimits/effect_dispatch.py` (`record_admitted`) and
  `buildlimits/requester_metrics.py` (`finished_fields`) emit
  `request_admitted` and `request_finished` with `wait_seconds`;
  `buildlimits/metrics_schema.py` is the closed vocabulary and
  `buildlimits/metrics_report.py` the summary.
- `buildlimits/status.py` builds the status document; `queued_requests` lists
  waiting requests.
- `buildlimits/config.py` is at the 400-line ceiling; sibling modules
  (`config_retention.py`) hold settings groups, and this plan follows that
  pattern.
- `modelcheck/` is the FizzBee tooling (ADR 008). `models/admission/coupling`
  and `models/admission/transaction` are the two W1 halves; `make model-check`
  runs them under `fizz`, `make model-fidelity` checks drift, and
  `tests/test_model_drift.py` asserts the halves cover the production inventory.
- Tests: pytest with Hypothesis and pytest-bdd under `tests/`. The gates are
  `make check-fmt lint typecheck test markdownlint nixie`; this agent runs each
  through the shared gate-slot wrapper, sequentially.

Budget survey: the closest comparable changes are the cache-outcome plans
(`issue-68-...`, `issue-69-...`, `issue-72-...`), which grew by repeated
tolerance increases because their scope was discovered during implementation.
This plan fixes its scope up front (no wire, no effects, no new `Admission`
methods) and carries a one-third contingency.

## Conformance basis

No Terms of Reference exists for this repository. Upstream artefacts, at
`746c8d8`:

- Issue #109 (the requirements) and issue #71 (the shared mechanism).
- RFC 0001, FizzBee model of admission and recovery: properties S2 and L2,
  fairness F1 to F7, and the model-check workflow.
- RFC 0002 section 3B, bounded bypass, invariants Q1 to Q4.
- ADR 008 (model-check tooling), ADR 009 (gauges), and the metrics schema
  contract that fields carry no identifiers.
- New: ADR 017 (priority admission for gating compiles), written in EP-M1.

Requirements and gaps:

- `REQ-classify`: a request is classified gating or ordinary from flags.
- `REQ-bounded`: no request is bypassed more than K times (Q3); Q1 and Q2
  hold.
- `REQ-switch`: priority defaults to `off`, preserving FIFO admission order.
  Metrics and status report request classes in both modes.
- `REQ-observe`: wait is recorded and reported split by class; status shows
  waiting counts by class; recording never influences admission.
- `REQ-model`: the design is model-checked, including the no-starvation
  property, before it is enabled anywhere.
- `GAP-reserve`: the optional reserved slot is deferred (D2).

Trace:

```plaintext
REQ-classify -> EP-M2 -> tests/test_priority_class.py
REQ-bounded  -> EP-M3 -> tests/test_admission_priority_properties.py
REQ-switch   -> EP-M3, EP-M4 -> tests/test_admission_priority.py, tests/test_config_priority.py
REQ-observe  -> EP-M4 -> tests/test_priority_observation.py
REQ-model    -> EP-M5 -> models/admission/priority, make model-check
```

## Verification plan

### Abstract model

A waiting queue is a sequence of requests in arrival order, each marked
preferred or ordinary and carrying a bypass count. A selection step picks one
index to admit. Let `first` be the index of the oldest preferred request.
Selection returns `first` when `first > 0` and every request before it has a
bypass count below K; otherwise it returns index 0. Admitting index `i`
increments the bypass count of every request at an index below `i`. With K
equal to 0 the rule always returns 0, which is first-in, first-out.

### Invariants and lemmas

- `INV-bounded` (Q3): at every step, every waiting request's bypass count is at
  most K, and, counted independently from the admission order, no request is
  admitted after more than K later-arriving requests.
- `INV-fifo-off`: with K equal to 0, or with no preferred request waiting, the
  admitted order equals the arrival order.
- `INV-progress` (L2): a waiting request is admitted within its queue position
  at arrival plus K further admissions, so under fair token arrival it is
  eventually admitted however many preferred requests keep arriving.
- `INV-accounting` (Q1, S2): token conservation and one token per group are
  unchanged: selection changes only which request takes the token.
- `L-classify`: classification is a total, fail-closed function of
  `(argv, env, cwd)`; unknown or malformed input is ordinary.

### Axioms (trusted, not verified here)

- `AXIOM-cargo-flags`: Cargo invokes proc-macro compiles with
  `--crate-type proc-macro`, build scripts with
  `--crate-name build_script_<n> --crate-type bin`, and autocfg probes with
  stdin input and `--out-dir` set to `OUT_DIR`. Source: Cargo and autocfg
  behaviour, exercised by recorded argument vectors in
  `tests/test_priority_class.py`. Boundary: the classifier.
- `AXIOM-fair-tokens`: the pool eventually delivers a requested token (RFC 0001
  F5). Boundary: the liveness result only.
- `AXIOM-fizzbee`: the pinned checker v0.5.4 explores the transcribed model
  correctly (ADR 008); the fixpoint comparison guards truncation.

### Methods per obligation

- `L-classify`: parameterized tests over recorded Cargo and autocfg argument
  vectors plus negative cases; a Hypothesis property that no generated vector
  lacking the three shapes is gating, and that a vector built from a gating
  shape stays gating under benign flag reordering. Artefact:
  `tests/test_priority_class.py` and `tests/test_priority_flag_order.py`.
  Non-vacuity: a mutation that drops the `bin` requirement for the build-script
  rule must fail the library negative case.
- `INV-bounded`, `INV-fifo-off`, `INV-progress`: a Hypothesis
  `RuleBasedStateMachine` driving `Admission` with generated submissions,
  cancellations and token arrivals, checking the bounded-bypass bound against
  an oracle computed from the admission log alone (the count of later arrivals
  admitted first), not from the implementation's counters; and a pure property
  on `admission_selection.choose`. Artefact:
  `tests/test_admission_priority_properties.py`. Non-vacuity: a generator
  classification check that preferred and ordinary requests both arrive and
  that promotions occur; a seeded fault test that disables the bound and is
  rejected by the oracle.
- `INV-bounded` and `INV-progress` again, exhaustively within bounds: a
  FizzBee model, `models/admission/priority`, asserting Q3 (safety) and L2
  (always-eventually, tracked request). Non-vacuity: probes that a promotion
  and a bypassed ordinary request are reachable; seeded faults removing the
  bypass guard must fail Q3 (finite counterexample) and L2 (lasso).
- `INV-accounting`: the existing `tests/test_admission.py` state machine and
  the model's S2 conservation assertion.

### Formal verification decision

State-machine model checking is justified: the property is an ordering and
liveness property of a queue under an adversarial environment, which examples
do not establish. A theorem prover would add proof for all K and queue lengths;
it is not needed because the Hypothesis oracle covers larger sizes and the
argument in the ADR is a three-line induction. The model leaves wall-clock time
and the classifier's flag grammar unverified; the latter is covered by tests.

### Suggested BDD features

Proposed, not adopted (the repository's behavioural suites are pytest-bdd, and
the unit and property tests above carry the acceptance): "Given a busy pool and
`admission_priority = gating`, when a proc-macro compile arrives behind five
ordinary compiles, then it is admitted next; and the fifth ordinary compile is
not bypassed more than `priority_max_bypass` times."

## Plan of work

### `EP-M1` plan and decision record

Write this plan and
`docs/adrs/adr-0017-priority-admission-for-gating-compiles.md`, index the ADR in
`docs/contents.md`. Gates: `make markdownlint nixie check-fmt`.

### `EP-M2` classifier

Red: `tests/test_priority_class.py` fails on import. Green: implement
`buildlimits/priority_class.py` with `PriorityClass` and `classify`. Pure, no
I/O, no import of wire or supervisor modules.

### `EP-M3` bounded-bypass selection

Red: `tests/test_admission_priority.py` and
`tests/test_admission_priority_properties.py` fail (`submit` has no `preferred`
argument). Green: add `choose` and `Priority` in
`buildlimits/admission_selection.py`. The `Admission.priority` instance owns
`preferred`, `bypass` and `max_bypass`. The effective bound defaults to zero
(first-in, first-out). Share one helper for clearing the queue.

### `EP-M4` configuration, wiring and observation

Red: config, supervisor and metrics tests. Green: `admission_priority` and
`priority_max_bypass` in a new `buildlimits/config_priority.py` wired into
`SupervisorConfig`. `Pending` classifies the request at construction.
`supervisor_accept.accept` passes `preferred` to `submit`. The supervisor uses
`config_priority.priority_for` to set the effective bypass bound. The field
`priority_class` joins the metrics vocabulary and is emitted on
`request_admitted` and `request_finished`; the report splits wait percentiles
by class; the status document shows waiting counts by class and each queued
request's class.

### `EP-M5` model

Add `models/admission/priority/{priority.fizz,configurations.toml,fizz.yaml}`,
register it in `MODEL_DIRS`, `tests/test_model_drift.py` and the artefact
tests, run `make model-fidelity` and `make model-check` through the gate slot,
and save the traces of the seeded faults.

### `EP-M6` closure

Users' guide (switch, classes, measurement), developers' guide (selection
primitive, model), ADR status, ExecPlan outcomes; full gates; draft pull
request.

## Concrete steps

Working directory:
`/data/leynos/Projects/buildlimits.worktrees/issue-109-priority-admission`.
Every gate runs through the shared slot wrapper, sequentially:

```plaintext
G=<scratchpad>/gate-slot.sh
$G -m 16G make check-fmt
$G -m 16G make lint
$G -m 16G make typecheck
$G -m 16G make test
$G -m 16G make markdownlint
$G -m 16G make nixie
```

Focused: `$G -m 4G timeout 900 uv run pytest -q -n 0 <paths>`. An exit status
of 137 means stop and report. This section is updated with the transcripts as
the milestones land.

## Validation and acceptance

- `make test` passes, and the new tests fail before their implementation.
- `make model-fidelity` is clean and `make model-check` meets every
  expectation: Q3 and L2 hold at the fixed configuration; the seeded no-bound
  configuration fails Q3 as a finite counterexample and L2 as a lasso.
- With `admission_priority = "off"`, the original FIFO ordering tests pass.
  Status and metrics tests cover the added class fields in both modes.
- The measurement acceptance (lower median and p95 for gating units on
  `rohga`, no significant ordinary p95 regression, median `cargo build` wall
  time) is an operational follow-up that this change enables but cannot
  perform; it is recorded as outstanding.

## Idempotence and recovery

All steps are re-runnable. A failed model check leaves only `.model-check/`
scratch output. Remove the setting and restart the supervisor to restore FIFO
order. Class reporting continues, and existing journal entries are retained.

## Artefacts and notes

- Review validation on Python 3.14 with two pytest workers passed 5,639 tests
  with 99 skipped. All 37 model checks passed, including the exact
  `TrackedBypassed` reachability verdict. The systemd run passed 47 tests with
  two skipped. Formatting, lint, type checking, dependency audit, Markdown and
  diagram checks passed. The negative control now supplies the first disallowed
  bypass directly, avoiding a second search under load. The randomized state
  machine still checks the production selector.

- Model check: `make model-check` passes 37 tests; the priority matrix meets
  11 expectations, 0 unmet.
- Earlier gates: `make check-fmt lint typecheck markdownlint nixie` pass.
  `make test` passes everything except an intermittent set of outcome-store
  writer tests (`the writer left N fixture rows unanswered`,
  `the writer worker did not stop within its bound`), which vary from run to
  run, pass alone when the host is quiet, and fail identically on the previous
  commit, which touches none of that code. The host load average was 17 to 35
  throughout.

### Review follow-up at `d85b3ee`

- `make check-fmt`, `make lint`, `make typecheck`, `make test`,
  `make markdownlint`, `make nixie`, and `make model-fidelity` passed.
  `make test` reported 5,653 passed, 102 skipped and 89 snapshots; all 37 model
  checks passed at `3842a5f` with unchanged model inputs. The three new
  isolated systemd launch scenarios passed.
- The full opt-in systemd run reported 32 passed, 2 skipped and 18 failed.
  Seventeen failures lacked journal evidence; an independent fresh journal
  probe was not visible to `journalctl --user`, whose latest entry was over
  eleven hours old. This supports a journal-environment problem but does not
  establish the cause of every failure. The remaining slot assertion is tracked
  by #128 and #133, both open at this review. The rerun below covers all 18
  cases.
- The PR size overrun was escalated: the comparison reported 50 changed
  non-plan files, 2,647 code/test/model lines and 681 generated trace lines. No
  explicit size exception is recorded. The renewed instruction is to merge the
  PR once it reaches equilibrium, retaining the default-off setting.

### Policy extraction at `fdbafac`

The required gates passed with 5,662 tests, 102 skips and 89 snapshots. The
model inputs remain unchanged from the 37 passing checks. All three launch
scenarios passed on rohga. An isolated Rocky Linux 10 user manager with a
readable journal passed 46 systemd tests, including all 18 earlier failures. Of
six skipped cases, four passed on rohga and two required an unset
`DYLINT_LIBRARY_PATH` to be configured. This gives 50 distinct passes and two
skips across the two environments. The rerun does not establish a fix for #128
or restore the host journal.

### Classifier negative control at `2c3111e`

In a fresh Python process, replace
`facts.has_build_script_name and facts.is_binary` in `priority_policy.decide`
with `facts.has_build_script_name` in memory. Run
`pytest -q -n 0 tests/test_priority_class.py -k
library-merely-named-like-a-build-script`.
The selected test failed because the mutant returned `GATING` for the library
instead of `ORDINARY`. The same selection passed in a fresh unmodified process
(one passed, 50 deselected). No mutation was written to disk.

The full suite at this revision passed 5,679 tests with 102 skips and 89
snapshots. All three host priority scenarios passed. The added Hypothesis
property permutes whole options with their operands for all three gating shapes
and a named library.

## Interfaces and dependencies

No new dependencies. New modules include `buildlimits/priority_class.py`,
`buildlimits/priority_policy.py`, `buildlimits/supervisor_accept.py`,
`buildlimits/admission_selection.py`, `buildlimits/config_priority.py`.
`Admission.submit(request_id, *, cacheable=True, preferred=False)` records the
preference. `Admission.priority` holds a `Priority` whose `max_bypass` defaults
to zero. `SupervisorConfig` gains `admission_priority: str = "off"` and
`priority_max_bypass: int = 4`.

## Revision note

- 2026-12-11: initial plan, written with the first commit.
- 2026-12-16 (`3842a5f`): record explicit `--emit` containment in D4.
  The `_is_probe` regression covered an escaping destination. Configuration
  tests share `config_support.load_config_text`.
- 2026-12-16 (`606f4a6`): link the implementation plan and explain FIFO
  migration when the switch stays off.
- 2026-12-16 (`1396e80`): reject response files before pairing flags and
  operands, including a response file in operand position.
- 2026-12-16 (`f4fc084`): consume rustc operands before counting inputs.
  A search path of `-L -` alone cannot establish a stdin probe.
- 2026-12-16 (`d85b3ee`): pass listener callbacks to `supervisor_accept.accept`
  and dispatch its returned effects in the supervisor. Record the host failures
  alongside the successful priority scenarios.
- 2026-12-16 (`fdbafac`): separate immutable compile facts from the policy
  decision and record the journal-visible rerun.
- 2026-12-16: reject repeated `--crate-name`, `--out-dir` and `-o` across
  all three rules. Both `--crate-type` and `--emit` remain repeatable.
- 2026-12-16: restore the read-only boundary of `Gauges`. Keep output path
  checks in `priority_outputs` and count each queued class from the rows
  reported to the operator.
- 2026-12-16: qualify FIFO preservation and the build-script heuristic.
  Record the binary-requirement mutation and exercise benign option ordering.

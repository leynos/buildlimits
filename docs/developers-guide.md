# buildlimits developer's guide

This guide is for maintainers and contributors. It is the operating manual for
working on buildlimits as it exists: the local quality gates, the supervisor's
internal interfaces and their invariants, the test suite and its helpers, and
the static-analysis exceptions the repository carries. Operator behaviour is in
the [user's guide](users-guide.md).

## 1. Normative references

These documents take precedence over this guide when they disagree with it:

- The design, the cache composition rules and the metrics schema are recorded
  upstream in dev-env-rocky: the [concurrent build limits RFC][rfc],
  [upstream ADR 011][adr-011] on sccache under compile admission,
  [upstream ADR 012][adr-012] on the provisioning collection and
  [upstream ADR 013][adr-013] on compile-admission metrics.
- [ADR 001](adrs/adr-0001-graceful-supervisor-restart.md) records how a
  supervisor restart cancels nothing: the graceful `SIGTERM` stop, the
  adapters' retry and the start-up stop of a live cache.
- [ADR 012](adrs/adr-0012-attributed-server-drain-release.md) records the
  local server-drain release rule and its capacity-attribution limit.
- [ADR 019](adrs/adr-0019-lease-descriptors-close-on-exec.md) records why the
  adapters mark rust-cleanup lease descriptors close-on-exec and then remove
  the variable that names them.
- The [repository layout](repository-layout.md) names every path and its
  responsibility.
- The [documentation style guide](documentation-style-guide.md) governs all
  prose, and the [scripting standards](scripting-standards.md) govern helper
  scripts.

The provisioning code — the `devhost.buildlimits` Ansible collection and its
Molecule scenarios — stays in dev-env-rocky. This repository owns the Python
package, its tests and the console scripts the collection installs.

## 2. Local workflow and quality gates

`make all` is the aggregate gate. It runs, in order and never in parallel,
`check-lock`, `build`, `check-fmt`, `lint`, `typecheck`, `test` and `spelling`.
Run `make markdownlint` and `make nixie` after documentation changes, and
`make audit` for the dependency vulnerability check. Narrower targets are for
investigating a specific failure; reconcile with `make all` before committing.

| Target                       | What it runs                                                                                        |
| ---------------------------- | --------------------------------------------------------------------------------------------------- |
| `make check-lock`            | `uv lock --check` before the mutable dependency sync                                                |
| `make build`                 | `uv sync --group dev` into `.venv`                                                                  |
| `make check-fmt`             | Ruff 0.17.8 format check and mdtablefix 0.6.1 table check                                           |
| `make fmt`                   | Applies Ruff formatting, import sorting and Markdown table fixes                                    |
| `make lint`                  | Ruff, Interrogate (100%), Pylint and DF12 lints, Ambrleaks, Skylos, Vulture, duplication, actions   |
| `make typecheck`             | `ty` 0.0.89 against the project interpreter (`--python .venv`)                                      |
| `make test`                  | pytest under xdist over `tests/` and the package's doctests                                         |
| `make test-systemd-user`     | The host acceptance scenarios marked `systemd_user`; see §11.4                                      |
| `make test-sccache-host`     | Opt-in real-sccache checks; see §11.4                                                               |
| `make test-host-latency`     | Opt-in quiet-host latency acceptance; see §11.4                                                     |
| `make test-kache-host`       | Opt-in health and cacheable-compilation checks against a real kache; see §11.4                      |
| `make fizzbee`               | Installs the pinned FizzBee checker into the shared XDG cache; a second run is a no-op              |
| `make model-fidelity`        | All three model drift reports and `tests/test_model_drift.py`; cheap, and run on every pull request |
| `make model-check`           | All three W1 matrices at the plan's bounds, then the `fizzbee`-marked judgement; nightly only       |
| `make spelling`              | The shared en-GB-oxendict `typos-config-builder` gate                                               |
| `make predict-dataset`       | Snapshots this host's recorded cache outcomes into `build/predict/history.jsonl`                    |
| `make predict-benchmark`     | Compares the cache-hit predictors over that snapshot; see §2.2                                      |
| `make outcome-archive-bench` | Measures archiving one segment and prints a JSON report; see §9.1                                   |

_Table 1: Make targets and the gates behind them._

Python sources are discovered through Git, tracked and untracked, so `git init`
must have run before the first gate. `make all` starts with `make check-lock`,
and both `build` and `build-release` depend on it. Direct builds, format and
format-check commands, and release builds therefore fail on stale project
metadata before `uv sync` or `uv run` can update the lockfile. The tool-pin
contract requires the isolated `TY_VERSION` and `RUFF_VERSION` defaults to
match their exact pins in the dev group. When bumping ty or Ruff, update its
Makefile default in the same change and fix any new diagnostics. Both tools run
in isolation; `typecheck` passes `--python .venv` so ty resolves imports from
the project environment.

### 2.1. The Python 3.14 baseline

The package requires Python 3.14. Annotations are therefore evaluated lazily
(PEP 649), and the DF12 lint `redundant-future-annotations` rejects
`from __future__ import annotations`. Two consequences matter in this codebase:

- `dataclasses.fields()` reports a field's type as the type object, not its
  source text. `config._CONVERTERS` is keyed by type for that reason.
- `inspect.signature` evaluates annotations eagerly, so a name imported only
  under `typ.TYPE_CHECKING` raises `NameError` when something introspects a
  signature. `mock.Mock(spec=SomeClass)` does exactly that; spec a mock by
  attribute names (`spec=dir(SomeClass)`) instead.

### 2.2. Running the prediction benchmark

Two targets compare longitudinal cache-hit predictors against the outcomes this
host has already recorded. The input is a snapshot, never the live store, so a
result can be reproduced from a file.

| Target                   | What it writes                                                           |
| ------------------------ | ------------------------------------------------------------------------ |
| `make predict-dataset`   | `build/predict/history.jsonl`: the store's events with identities hashed |
| `make predict-benchmark` | `results.json`, `results.md` and `timings.json` under `build/predict/`   |

`make predict-benchmark` depends on the snapshot target and extracts one when
the file is absent. The command prints `results.md` and the latency table;
`results.md` holds one comparison table, the calibration and ablation tables,
and the Brier-by-origin breakdown. `results.json` is byte-identical for the
same snapshot, config and seed, so it can be diffed between runs. The measured
latency is host-specific and therefore lives in `timings.json` and the printed
table only, never in `results.json` or `results.md`. Single-predictor latency
and ensemble combination latency are reported in separate tables: an ensemble
only combines answers its components had already produced, so its elapsed time
is not a prediction time.

`buildlimits/predict/config.json` pins every parameter, including the training
fraction, the bootstrap seed, and `minimum_labelled_events`. A run with fewer
labelled events than that minimum reports `insufficient data` with the counts
it did see; it never substitutes a synthetic stream for real history. A run
that clears that minimum but holds too little of it in the held-out period
reports `insufficient held-out evidence` instead of a negative result: no
comparison was paired over `minimum_scored_events` rows, or every paired row
fell in a single bootstrap block, in which case the resampling has no width to
judge.

The replay predicts at admission, never at batch application. An event is
predictable only when the source recorded an admission time that is not later
than the event's own label time; an event with a missing or retroactive
admission time is not predicted, not scored, and never trains a predictor,
because reading a missing timestamp as pre-admission availability is exactly
the leak this ordering exists to prevent. At a prediction moment the history
holds the eligible hit/miss labels observed strictly earlier and nothing else,
so a label observed at that same moment cannot inform any event admitted then.
Events sharing an admission moment are answered together, in store order, so a
tie is resolved reproducibly. Age and load are measured at that moment from the
same released labels, so a build still running at its own admission sets no age
and adds no load, and an unknown outcome never becomes history. The report
counts the admission moments, the events without a usable admission time, the
labels delivered before a prediction and the labels too late to inform one as
`moments`, `unavailable_admission`, `applied_labels` and `unapplied_labels`.

The tuning/held-out phase is still assigned from label time, because a store
writes its labels in batches; the boundary never falls inside a batch, so every
row a store wrote together stays in one phase. The phase decides which rows a
predictor is scored on, not when it is answered. The fixed ensemble's weights
are fitted only on tuning labels observed before the earliest held-out
prediction moment, so a tuning label that arrived after the first held-out
decision cannot shape them. Because those weights are fitted retrospectively,
applying them back over the tuning rows would not produce walk-forward scores,
so the fixed ensemble is scored on held-out rows only and its tuning scores are
reported as missing with that limitation stated. The equal and adaptive
ensembles learn only from labels already delivered, so they are scored on both
phases. The best single each ensemble is compared against is chosen on the same
tuning rows the weight fit could read, so a late label cannot decide the
comparator either. Those candidates are ranked on one population: the tuning
rows every contender answered. A single that abstains on the hard rows would
otherwise be scored on a smaller, easier set and could become the baseline
every ensemble is measured against without ever having faced those rows. A
single that answered too little to be ranked does not shrink the population the
others share.

The bootstrap resamples blocks of consecutive stream positions rather than of
answered rows alone. An abstention keeps its position as an empty slot, so a
block can never splice together two answered rows that many original events
apart; each replication averages only the values it actually drew. The interval
reports the answered pairs it used and the stream positions its blocks span,
which differ whenever a predictor abstains. Each predictor's difference from
the base rate is tested at the configured `bootstrap_alpha` divided across
every predictor the verdict could name (Bonferroni), so the verdict as a whole
holds at the level the config pins rather than giving several predictors
independent chances to clear zero on noise. `results.json` records that
per-comparison level as `verdict_alpha`, and the comparison table labels its
interval column with it. The commit named in the report is read from the
repository that holds the benchmark module, and only when that repository
tracks the module's own path; an installed copy therefore reports `unknown`
rather than borrowing its host project's commit.

Admission times are the one input the existing records cannot always supply. An
outcome-store record carries a label time but no admission time; an adapter
journal row carries metrics without a compilation identity; a supervisor
journal row carries queue events without a compilation identity. None of those
sources can be joined into a per-compilation admission history, so the
benchmark reports the correlation it could not establish rather than inventing
one: the journal note records the records it saw, the retention span they
cover, the supervisor restarts it witnessed and whether the query reached its
cap, and it is context only. On a host whose store holds no admission times
every event is unpredictable, and the run reports
`insufficient admission times` with those counts instead of substituting a
synthetic stream.

`results.md` ranks every predictor that scored held-out rows by Brier score and
places the under-powered ones after the qualified, so a predictor with a
handful of rows cannot head the list. Calibration bins are reported for every
predictor with a scored held-out row, not only the leader, and the comparison
table carries each predictor's coverage, scored row count, calibration error
and difference from the base rate with its interval.

`make predict-dataset` refuses any `--output` path that resolves to the store
it is reading, including through a symbolic link, so it cannot replace the
outcome store with a snapshot document. An output path that cannot be written,
such as a directory or a read-only location, is reported as a command failure
with status 1 rather than a traceback.

The command's closed-history evidence is measured against the retention floor
the archiver recorded in `retention.json`. A recorded floor is passed to the
segment scan, so a prefix retention deleted on purpose is not reported as lost
history. A floor that exists but cannot be read is not a fresh store: every
absent sequence below the survivors could be retention's work or real damage,
so the command records the inventory as unavailable and keeps the rows it
already read rather than printing a gap count derived from an unknown floor.
The quarantine directory is counted from its regular files, because a
quarantined file's name carries its fault reason and a random token rather than
a sequence; a directory that cannot be listed makes the inventory unavailable
for the same reason.

### 2.3. The prediction domain boundary

`buildlimits.predict` follows the same dependency rule as the admission core:
values and decisions sit in domain modules, and everything that reaches outside
the process is an adapter at its edge. The domain modules are `accounting`,
`bootstrap`, `comparison`, `config`, `dataset`, `diagnostics_codec`,
`diagnostics_generations`, `ensemble_runs`, `ensembles`, `evaluation`, `events`,
`fitting`, `harness`, `journal_codec`, `journal_provenance`, `metrics`,
`observer_accounting`, `phases`, `populations`, `predictors`, `probability`,
`render_sufficiency`, `report`, `report_blocks`, `report_codec`, `scoring`,
`snapshot_clock`, `snapshot_diagnostics_join`, `sufficiency` and `timing`.

`accounting` is the bounded label-loss value: it folds decoded store rows into
counts by cache result, outcome reason, attribution, origin, parser class,
child sighting, sccache version and generation digest, and reports the labelled
and cacheable denominators plus admission-time coverage. It holds no store
reader and no journal reader, so the same value describes a snapshot taken by
the command and a document read back by the benchmark. `by_generation` counts
submissions per salted generation digest, with `unrecorded` for a row that
names none; only an attributing reading writes a digest, so the count describes
windows the recorder proved rather than inferring a generation from a window's
end boundary.

`events` carries the label-time provenance flag, and the replay honours it in
one place. An `Event` whose `label_observed_verified` is false has a recorded
observation time that is only a lower bound, so `events.scored_label` returns
None for it and neither training, scoring nor the phase schedule can use it.
`history.released_labels` therefore withholds it, and
`history.unverified_label_count` measures it for the report. The flag is copied
from the store row's own `label_time_provenance`, so a version 3 row the fixed
recorder wrote is verified and is scored, while a version 1 or 2 row decodes
that field as `None`, is emitted unverified, and is withheld. The benchmark's
own synthetic streams state their times are verified. Changing this rule means
changing `scored_label`, so the three consumers cannot drift apart.

`observer_accounting` folds the recorder's journal events into the observer
denominators. Its append total counts only `operation == "append"` results: a
compaction reports the rows it retained and a seal the rows it released, so
summing them as appends would count one row several times. Those operations
stay visible in `by_store_operation`. `record_omitted` and `by_omission_reason`
count the published outcomes that produced no store row, by the closed
`RecordOmission` reason the recorder copies onto each event. An event that
carries no omission field, as an older recorder wrote it, is counted in
`record_omitted_unrecorded` instead, so absence is never presented as a measured
`none`. Those counts name the categories a published outcome can fall into —
appended outcome row, pre-store omission, discarded write, outstanding queued
write — and they do not prove the four add up to every outcome. An append also
counts a reading's window summary, a discard also counts an eviction, and a
queued write still outstanding is not measured, so the totals cannot be
correlated term by term.

None of those modules imports a file-system, JSON, process or command module,
and none imports an adapter. `journal_codec`, `diagnostics_codec` and
`report_codec` are domain modules even though they build documents: none of
them parses or writes JSON itself. `journal_codec` converts the journal
provenance in both directions, `diagnostics_codec` does the same for the
snapshot's label-loss block and refuses a block that does not reconcile, and
`report_codec` only encodes values into plain mappings through its `*_to_dict`
functions and never decodes one. Encoding the diagnostics is a domain concern
because the same module both states every count the report prints and checks
the totals that make those counts evidence; keeping the two directions together
is what stops the writer and the loader disagreeing. The report's `data` block,
including the snapshot's source and summary counts, is built by `report_codec`,
so the domain report never reaches the JSON codec. `snapshot_diagnostics_join`
compares the diagnostics block with the source counts and the event rows, so it
is a domain module too: it describes which documents name one history and
touches no document format beyond the values it is handed. `snapshot_codec` is
outside the list because it does read and write JSON document fragments, and
`snapshot_store` owns the file those fragments go to.

The snapshot document is format version 7, and versions 1 to 7 are accepted.
Version 7 adds `record_evidence` to the correlation evidence a version 5 event
carries, so a repeated attempt can be checked against the whole reading rather
than the fields the replay maps. A document states its own version and its rows
are decoded in that version's shape: a field a version could not write decodes
as absent rather than guessed, and a version 5 or 6 document loads with no
`record_evidence`, which makes a repeated attempt ambiguous rather than
duplicate.

The adapters are `config_loader` (reads and validates the packaged
configuration), `snapshot_store` (parses and writes a snapshot document),
`report_writer` (writes a report to a directory), `dataset_report` (prints a
snapshot's counts for a user, which makes it an output adapter rather than a
domain value), `records` (decodes the outcome store into events), `provenance`
(`git_revision`: the commit that tracks the module), `paths` (`same_file`:
whether two paths name one file), `dataset_inputs` (every file a snapshot
reads, and whether its output would replace or sit beside one),
`dataset_journal` (the journal lookback option and the provenance note) and the
two commands `dataset_cli` and `benchmark_cli`.

`tests/test_predict_boundaries.py` enforces the rule. It parses each listed
domain module's imports, resolves relative forms against the module's package
so both `from .config_loader import load_config` and
`from . import config_loader` are seen, and fails on an infrastructure module
or an adapter. A forbidden module is matched by its exact name or as the head
of a dotted name, so `import os.path` and a submodule of an adapter are caught
as well. A companion test fails when the list names a module that does not
exist, so a rename cannot quietly skip the check.

## 3. Architecture overview

The supervisor is a functional core with an imperative shell. Decisions live in
`admission`, which performs no input or output and returns a list of effects;
the shell carries those effects out.

The admission core uses only Python's standard library. The package's
OpenTelemetry SDK dependency supplies traces; the adapter loads it only when a
restart requires a retry.

For screen readers: the following sequence diagram shows Cargo's call to the
adapter, query classification or admission, scope placement and token return.

```mermaid
sequenceDiagram
    participant Cargo
    participant Adapter as build-limits-rustc
    participant Supervisor
    participant Pool as /dev/guild
    participant Scope as compiler scope
    participant Compiler
    Cargo->>Adapter: rustc arguments
    Adapter->>Adapter: Check admitted scope, then classify exact query
    alt Already admitted or allow-listed query
        Adapter->>Compiler: exec directly
        Compiler-->>Cargo: query or nested compile result
    else Compile or uncertain invocation
        Adapter->>Supervisor: compile request and passed descriptors
        Supervisor->>Pool: read one token
        Supervisor->>Scope: fork held child, start transient scope
        Supervisor->>Scope: release child once placed
        Scope-->>Supervisor: scope empties
        Supervisor->>Pool: return token
        Supervisor-->>Adapter: finished with exit status
        Adapter-->>Cargo: same exit status or signal
    end
```

_Figure 1: Query dispatch and direct execution or admission of compile
requests._

Cargo runs `build-limits-rustc <compiler> <arguments...>` as `RUSTC_WRAPPER`, or
`build-limits-rustdoc <arguments...>` as `RUSTDOC`. The adapter connects to
`$XDG_RUNTIME_DIR/buildlimits/supervisor.sock`, sends a compile request
carrying its inheritable descriptors, and relays the result. The supervisor
queues the request, reads one token for it, forks a held launch child, moves
that child into a new transient scope under `buildlimits-compilers.slice`, and
releases it to execute the compiler. It returns the token once the scope has no
processes left. Before requesting admission, `adapter._main` preserves the
already-admitted-scope check and then classifies the rustc entry point. Only an
exact query match runs directly outside a scope; every compile or uncertain
invocation follows the token path. An adapter that finds itself inside an
admitted scope runs the compiler directly, so nested tools never ask for a
second token.

## 4. Package modules

Each module owns one decision. This table is the single module inventory.

| Module                                                                             | Responsibility                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| ---------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `admission`, `effects`                                                             | Pure state machine: queue, tokens, draining                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `admission`, `effects`                                                             | Pure state machine: queue, tokens, draining                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `admission_selection`                                                              | Pure selection of the next queued request, respecting preferred requests and the bypass bound                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `priority_outputs`                                                                 | Check all declared probe destinations against the supplied output directory using lexical path normalization                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `priority_policy`                                                                  | Combine immutable `CompileFacts` into a `PriorityClass` without reading compiler arguments, environment variables or paths                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `priority_class`                                                                   | Translate compiler arguments and environment into `CompileFacts` for `priority_policy.decide`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `config_priority`                                                                  | Validation and effective bypass bound for the admission-priority settings                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `supervisor_accept`                                                                | Uses supplied read and pause callbacks with `Admission`; submits a pending entry with `preferred=entry.is_gating` and returns effects for `Supervisor` to apply                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `admission_state`                                                                  | Group lifecycle values; the identifier-free `Counts` snapshot and the `Gauges` read-only views                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `supervisor`                                                                       | Event loop that carries out admission's effects                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `supervisor_polling`                                                               | Poll cadence and ordered server, pool and cache checks; no token-release decisions                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `supervisor_signals`, `supervisor_shutdown`                                        | `SIGCHLD` self-pipe wake-up; graceful and immediate stop sequencing                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `stop_report_wiring`, `supervisor_stop_report`, `stop_watch`, `stop_bounds`        | `ReportPort`, stage scheduling and report orchestration                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `stop_report_policy`                                                               | `priority_for` and `waiting_line`: stage priority and counts-only wording                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `stop_report_publication`                                                          | `ReportSinks`, independent journal and metric writes, and bounded failure records                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `supervisor_requests`                                                              | Failed-reply cleanup through `cancel_failed` and stage broadcasts through `notify_stage` and `notify_waiters`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `admission_cancellation`                                                           | Batched queue and group cancellation through `cancel_many`, shared by disconnect and failed-reply paths                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `supervisor_outcome_setup`, `supervisor_outcomes`                                  | Resource-free disabled shell and failure-isolated recording shell. `is_gate_due(progress, now, next_gate_at)` decides when the baseline gate may fire and replaces `supervisor_outcomes._is_gate_due`: with a baseline it is false until a launch in the attribution window has ended, and then it waits for the later of the recorder's next read and the gate time. `mint_generation()` returns a random 32-character lowercase hexadecimal token per supervisor process, path-free and host-free; `launch_payload(entry, salt, generation)` is the single constructor of a cached launch's `LaunchPayload`, including its `supervisor_generation` |
| `supervisor_wiring`                                                                | Builds the cache watch and recovery driver with one shared drain-age reader and driver-owned transaction                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `supervisor_observability`                                                         | Wires cached pressure, periodic gauges and drain observation into existing owners                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `effect_dispatch`                                                                  | Effect handlers and their metric and health mappings                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `requesters`, `pending_request`                                                    | Connections, queued requests and replies; recorded request data                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `request_connections`                                                              | Unrecorded sockets, received rights and refusals                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `request_validation`, `requester_metrics`                                          | Pure validation over explicit context; terminal metric fields                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `request_state`                                                                    | Compatibility re-export of `pending_request.Pending`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `request_observation`                                                              | The metric and journal dependencies one request table reports through                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `descriptor_policy`, `descriptor_budget`                                           | Pure budget arithmetic; OS sampling, retention accounting and status                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `listener_pressure`                                                                | Listener backpressure after accept-time exhaustion                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `groups`, `group_drain`, `group_exec`, `group_recovery`                            | Compiler scopes; terminate, escalate and empty checks; the exec-failure read, written at error priority; consumed-exit recovery                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `compiler_shim`                                                                    | Generates the per-compiler POSIX shell shim sccache runs; refuses rustup proxies (ADR 014)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `compiler_resolution`                                                              | Adapter-side resolution of a rustup proxy to its concrete compiler (ADR 014)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `request_marker`                                                                   | Parses and bounds the per-request marker files the shim writes (ADR 014)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `outcome_request_label`                                                            | Pure classification of one request from argv class, exit and shim evidence                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `outcome_recorder_request`                                                         | Reducer path for request-labelled launches, outside the counter window                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `group_compose`                                                                    | `LaunchCommand` and `compose_launch`: compose a launch from a label source and a cache backend, reserving the marker; `LaunchCommand.is_labelled` is what `Groups.place` records                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `request_labels`                                                                   | The `LabelSource` the groups use; holds the composer and the collector                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `request_composer`                                                                 | Finds the concrete compiler, installs its shim and builds a labelled request's argv and environment                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `request_collector`                                                                | Allocates, reads once and removes each labelled group's marker; owns `scope_unit`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `request_fallbacks`                                                                | The shared tally of requests left to the counter window, by closed reason                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `supervisor_placement`                                                             | Admitted compiler placement, terminal scope outcome and stop-mode classification                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `launch`, `launch_setup`                                                           | Held launch child and bounded setup diagnostics                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `oom_rank`                                                                         | `raise_score` and `OomRanker`: raise a held launch child's `oom_score_adj` before release, never lowering it and journalling a failure once; ADR 016                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `relocation`, `descriptors`                                                        | Pure descriptor placement planner; inherited-descriptor cleanup and plan execution                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `attributes`                                                                       | The caller's umask, niceness and resource limits                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `pool`                                                                             | The token device, read on a thread of its own                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `sccache`, `sccache_cgroup`, `server_watch`                                        | The managed cache's reachability, control-group reads and accounting; `SERVER_DRAIN` release                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `cache_backend`, `cache_backends`, `cache_modes`                                   | The backend protocols, the composition root that turns a mode into adapters, and the vocabulary                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `kache`, `kache_guard`, `compiler_argv`                                            | The in-scope cache's composition and health; stray-process reports; leading cache-layer removal                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `server_drain`, `drain_ports`, `drain_status`, `drain_faults`, `server_release`    | The `SERVER_DRAIN` lifecycle, the narrow ports its command reads, the read-only guidance and root predicates, the fault report and its retry budget, and the attribution rule that selects the groups a visible-work reading releases                                                                                                                                                                                                                                                                                                                                                                                                                |
| `cache_recovery`, `recovery_*`                                                     | The driver-owned transaction cell and effects, pure recovery policy and outlook, barrier, reclamation, trigger and guidance                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `cache_quiesce`                                                                    | Start-up stop of a live managed cache under the barrier, before the strict accounting                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `bus_properties`, `systemd`                                                        | Validated public-bus fallback for unit queries; transient scopes and unit jobs through `busctl`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `cgroups`, `startup`, `proc_trees`                                                 | Control-group reads, the restart barrier, diagnostic process trees and shared `/proc` identity parsing                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `protocol`, `replies`, `framing`, `frame_payload`, `wire`                          | Versioned JSON frames with passed descriptors                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `adapter`, `adapter_*`, `heartbeat`, `rustdoc`, `timing`                           | Cargo-facing entry points, restart handling, signal handling, progress and rustdoc                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `adapter_invocation`, `adapter_retry`                                              | Invocation state and deadline-preserving busy and restart retries                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `lease_fds`                                                                        | Marks rust-cleanup lease descriptors close-on-exec at adapter start-up                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `tracing`, `tracing_export`, `tracing_sdk_export`                                  | Bounded spans, the fixed journal schema and synchronous native-journal export                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `outcome_telemetry`                                                                | Maps recorder effects to bounded metrics and spans                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `outcome_replay`, `outcome_replay_scoring`                                         | H2 and H3 report types with their threshold verdicts, and the streaming folds that count their evidence                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `outcome_replay_cli`                                                               | The replay command over the local outcome store                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `predict`                                                                          | Snapshot, predictors, walk-forward harness and the cache-hit comparison report; its domain modules import no file-system, JSON or command module (see §2.3)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `predict.predictors`                                                               | The `Predictor` protocol: predict at one admission moment, learn from a delivered label                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `predict.paths`                                                                    | `same_file`: whether two paths name one file, including through a symbolic link                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `predict.dataset_inputs`                                                           | The files a dataset snapshot reads, and whether the output would replace or sit beside one                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `predict.provenance`                                                               | `git_revision`: the commit that tracks the benchmark module, or `unknown` when none does                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `predict.phases`                                                                   | The tuning/held-out split, placed between label batches so one reading never straddles the boundary, and the summary of where it fell                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `predict.populations`                                                              | The label populations the evidence gates read: recorded, independent, jointly usable, and the two timing halves that name which evidence a failing gate lacks                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `predict.dataset_journal`                                                          | The dataset command's journal lookback option and its best-effort provenance note                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `predict.render_tables`                                                            | The held-out comparison, calibration, ablation and origin tables in the prediction report                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `predict.render_sufficiency`                                                       | The report's data-sufficiency block: the denominators, admission coverage, withheld labels, the per-generation label-loss breakdown and closed-history loss a reader judges the scores against                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `predict.report_blocks`                                                            | The frozen `ReportData` value and `report_data`, which split a report document's `data`, `stats`, `source`, `journal` and `diagnostics` blocks; read by `render_sufficiency` and the other renderers                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `predict.snapshot_clock`                                                           | The chronology rules a snapshot must satisfy: verified label times in append order, and no label before a decision the file already recorded                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `predict.sufficiency`                                                              | The evidence-sufficiency decision: the population counts the gates are read against, the closed status vocabulary, and `evidence_status`/`has_evidence`; shared by the evaluation and its renderer                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `predict.timing`                                                                   | The per-event audit: the closed exclusion vocabulary, duplicate and conflict classification, the scored and uncorrelated counts, and `exclusions`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `predict.observer_accounting`                                                      | Bounded recorder counts from the journal, with appends counted apart from compactions and seals, and omitted outcomes counted by cause                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `outcome_record_time`                                                              | The canonical UTC text with a trailing `Z`, its strict parser, and the sentinel that separates an absent optional timestamp from a corrupt one                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `outcome_record_timing`                                                            | Version 5 timing fields, the bounded correlation tokens, and `bounded_token`, `valid_evidence` and `valid_fields`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_evidence`                                                                 | Covered history span and the sample limits every replay verdict states                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `utc_text`                                                                         | The system wall clock as aware UTC, re-exporting the canonical text helpers from `utc_format`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `utc_format`                                                                       | Pure canonical ISO 8601 UTC text with a trailing `Z`, and its parser, with no clock reads                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `retry_notice`                                                                     | The bounded line a command writes when it retries an unsettled reading                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `toolchain_env`                                                                    | Filesystem-only compiler lookup, loader-path repair and public `locate_executable` helper                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `rustc_query`, `rustc_query_grammar`, `rustc_query_workspace`, `rustc_cargo_probe` | Public dispatch and normalization; rustc argument grammar; wrapper identity; Cargo stdin grammar                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `service`, `service_readiness`, `config`                                           | The supervisor entry point, `READY=1` and `STATUS=` notifications, and settings                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `config_mode_keys`                                                                 | `foreign_key_error(values)`: the written-key rule for settings that only mean something under one cache mode or recording state; `config.from_mapping` runs it before range validation and raises `ConfigError` with the message it returns                                                                                                                                                                                                                                                                                                                                                                                                          |
| `config_retention`                                                                 | Retention settings, the `RetentionRule` alias and `retention_rules(header_floor)`; the old module-level `RETENTION_RULES` tuple is gone                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `config_values`                                                                    | Type coercion from parsed TOML values to supervisor field types                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `status`, `status_snapshot`, `status_client`, `status_render`, `status_cli`        | The status document, its transport, rendering and command                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `status_sections`                                                                  | Reading an optional nested status section, treating an absent or malformed one as empty                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `status_render_retention`                                                          | The retention line of the rendered status, naming the same bounds as the archive report                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `status_render_outcomes`                                                           | The optional cache-outcome section of the status summary: bounded counts and closed reasons only, with no attempt, generation, path or cache key                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `admission_readiness`                                                              | Pure admission-progress classification from health, ledger counts and recovery outlook                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `document_cli`                                                                     | Shared raw `--json` parser for status and recovery document commands                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `recover_client`, `recover_cli`                                                    | The recovery request and the `build-limits-recover` command                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `metrics*`, `journal`, `journal_native`                                            | Metric vocabulary, periodic gauge accumulator, native journal queries and reports                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `metrics_priority_report`                                                          | Finished request counts and wait percentiles grouped by priority class, when the window includes classified requests                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `journal_policy`                                                                   | Which supervisor lines are written, and at which syslog priority                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `journal_priority`, `metric_priority`                                              | The pure table of fault, recovery and archive states and the syslog priority each is written at; `metric_priority` reads it, and it reads no environment                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `journal_stream`                                                                   | Whether a stream is systemd's journal stream, and `line_prefix`, which turns a priority into the leading `<N>` only there                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `unit_faults`, `status_render_units`                                               | Failed `buildlimits-*` units and pending jobs read from the user manager through `busctl`, and their lines in the status text                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `outcome_vocabulary`                                                               | Closed cache-outcome and reading-reason vocabularies                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_stats`                                                                    | Pure parsing of supported sccache statistics into validated counters                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_attribution`                                                              | Pure whole-window classification of labelled sccache counter windows                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_footprints`                                                               | Approved sccache counter footprint table and the composition rules that accept a window delta                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `outcome_gate`                                                                     | Pure quiet-point decision for starting an outcome statistics reading                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `json_values`                                                                      | Pure JSON object and non-negative integer validators shared by boundary adapters                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `outcome_key`                                                                      | Pure, salted compile-request identity with local paths hidden, and `generation_digest`: the salted correlation key over `(invocation, pid, starttime)`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `outcome_key_arguments`                                                            | Canonical compiler arguments and selected Cargo environment for key digests                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `outcome_parser`                                                                   | In-memory sccache 0.14 Rust-parser prediction used for H3 evidence                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `outcome_record_format`                                                            | Typed outcome records and format-specific field validation                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `outcome_record_key`                                                               | Path-free cache key and toolchain-identity validation shared by the encoder and decoder, and the optional generation-digest shape check                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `outcome_record_lines`                                                             | Bounded JSON Lines scanning that turns a document or one raw row into parsed values                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `outcome_record_encode`                                                            | Deterministic JSON Lines encoding for cache-outcome store values, in the shape its document version holds                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_record_codec`                                                             | Strict JSON Lines decoding for cache-outcome store values                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_records`                                                                  | Public record API and pure age, count and byte compaction                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_store`                                                                    | Queue and worker plumbing for the non-blocking writer; bounded result reporting                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `outcome_store_state`                                                              | The writer's file state machine: compaction and bounded appends                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `outcome_store_read`                                                               | Bounded, read-only snapshot and decode entry point for the cache-outcome store                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `outcome_store_files`                                                              | Private-file primitives: no-follow opens, bounded reads and exclusive temporaries                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_store_io`                                                                 | Write-side and durable operations: append, replace, temporary install and rename sync                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `outcome_store_status`                                                             | Coherent active-file snapshots the writer publishes for status and retention reads                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `outcome_store_restart`                                                            | What a restart settles before the first append: a torn tail, an oversized segment, an expired file and a replaced salt domain                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `outcome_store_clock`                                                              | The wall and monotonic clock pair the writer reads together, plus `system_boot_id()`, `system_boottime()` and `BOOT_ID_PATH` for the archiver's guard, with optional `boot_id` and `boottime` providers on `Clocks`; each source returns `None` when unavailable                                                                                                                                                                                                                                                                                                                                                                                     |
| `outcome_store_sealing`                                                            | The writer's sealing transition into a closed segment                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `outcome_store_documents`                                                          | The sequence counter and the segment-metadata document builders, each document replaced atomically                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `outcome_store_tail`                                                               | Backward-chunked removal of an unterminated final row a stopped writer left                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `outcome_store_salt`                                                               | XDG state-path resolution and private per-host salt creation                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `outcome_retention`                                                                | Validated age, byte, record and headroom policy shared by the writer and archiver                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_retention_report`                                                         | Pure effective limits, active-history and retained-history value shapes, with one in-memory measurement                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `outcome_retention_history`                                                        | Combining the closed-history inventory with the active snapshot into one retained view                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `outcome_segments`                                                                 | Segment naming and layout derivation only                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_segment_inventory`, `outcome_segment_scan`                                | Read-only, content-free inventory of sealed and archived segments, and the filesystem walk that lists them                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `outcome_segment_sidecar`                                                          | One verified archive or sealed source's sidecar record, with strict validation                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `outcome_segment_state`                                                            | Reading the advisory sequence counter and retention floor                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_segment_gaps`                                                             | Bounded enumeration of the sequences missing from retained history                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `outcome_segment_removed`                                                          | The atomic removal record: renaming the segment's own file makes the deletion and its evidence one step, with reconciliation of a contradicted record and the floor-driven cleanup that retires it                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `outcome_sealed_scan`                                                              | Listing sealed sources and the writer metadata published beside them                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_sealed_trim`                                                              | In-place plain rewrite of one sealed source under a prefix trim, including its marker protocol and metadata repair                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `outcome_sealed_metadata`                                                          | The seal time a sealed rewrite preserves (`sealed_at_of`) and the metadata document that describes the published bytes (`write_sealed_metadata`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `outcome_archive_execute`                                                          | Planning, performing and installing the state of one locked run, leaving the operation choice to the command                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `outcome_archive_persist`                                                          | Installing one completed run's state: the retention floor, then the removal-record retirement it explains, then the report, through `install_state`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `outcome_archive_firing`                                                           | The cross-firing clock decision, the baseline each locked firing records, and the failure context that records it                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_archive_clock_guard`                                                      | Pure clock readings and the wall-versus-boot skew rule that withholds age eviction for one firing                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_archive_clock_state`                                                      | Reading and writing `clock-baseline.json`, naming an environmental read failure apart from an absent or damaged record                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `outcome_archive_retention_plan`                                                   | The age and capacity steps one inventory's retention decides, and the causes each eviction names                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `outcome_archive_pending`                                                          | The work a follow-up retention pass must still perform, decided only from values the caller supplies                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_archive_reconcile`                                                        | Settling a sealed source whose archive was already published                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `outcome_archive_allowance`                                                        | Composing a byte allowance with a trim's count and age rules, and pricing the document a plain rewrite emits                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `outcome_archive_cleanup`                                                          | Removal of abandoned temporaries beside the archive and sealed directories, and the removal markers a recorded floor retires                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `outcome_archive_render`                                                           | The plain-text report and diagnostics a terminal or journal reads                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_record_stream`                                                            | Bounded 64 KiB line streaming over plain and XZ sources                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `outcome_history`, `outcome_history_files`                                         | Cross-state history reader, and the private pinned files the streaming readers read                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `outcome_history_settle`                                                           | File identity and a repeated scan, used to detect a store that moved under a pin                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `outcome_history_stream`, `outcome_history_args`                                   | Re-iterable, salt-filtered stream over a pinned snapshot and the shared replay and dataset options                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `outcome_archive`                                                                  | Choosing the operation and deciding whether its clock reading can be trusted, mapping every fault to a closed report                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_archive_context`                                                          | Shared context and result values for one archive run                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_archive_active`                                                           | Bounded, read-only measurement of the active file for the byte budget, record cap and diagnostics                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_archive_plan`                                                             | Pure retention and repair plan from the inventory, including sealed metadata repairs and stale rewrite markers                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `outcome_archive_summary`                                                          | The plan summary a report carries, kept apart from the planner's own steps                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `outcome_archive_age`                                                              | Which closed history the age rule evicts whole, and which straddling archive it trims                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `outcome_archive_history`                                                          | The active-file snapshot and the retained-history summary the run report carries                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `outcome_active_history`                                                           | The pure active-file snapshot and measured-history construction shared by the planner, writer status and report                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `outcome_archive_budget`                                                           | Logical-byte and record budgets: oldest-first archive deletion, then one straddling trim                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `outcome_archive_sizes`                                                            | Planned entry and retained-store sizes shared by the budget walk and the run report                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `outcome_archive_run`                                                              | Performing one plan entry by entry, with quarantine and completed-work recovery                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `outcome_archive_evict`                                                            | Applying one plan's trims and deletions oldest-first, with quarantine and fault reporting                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_archive_evictions`                                                        | The closed eviction-cause vocabulary and the counters a report renders                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `outcome_archive_retain`                                                           | Bounded follow-up passes and the retention-only operation that never compresses sealed sources; the settled snapshot lives in `outcome_segment_inventory`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_archive_verify`                                                           | Streaming XZ write and verification, and the closed segment-fault reasons                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_archive_trim`                                                             | Prefix-trim policy and the policy-drop measurement a byte allowance composes with                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_archive_rows`                                                             | Decodes one segment's rows, tolerating a torn tail, and walks its records under the closed fault reasons                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `outcome_archive_encode`                                                           | Verified temporary archives and the sidecars that describe them                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `outcome_archive_quarantine`                                                       | Quarantine moves for files an archive run cannot trust                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `outcome_archive_files`                                                            | Per-segment archive, release, heal, trim, delete and quarantine operations; duplicate-sequence reconciliation lives in `outcome_archive_reconcile`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `outcome_archive_replace`                                                          | The replacement marker an archive rewrite leaves until a sidecar describes the bytes that were published                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `outcome_archive_lock`                                                             | The archive lock and the disk-headroom guard for one run                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `outcome_archive_fs`                                                               | Private file primitives: no-follow opens, exclusive temporaries, no-clobber publication, descriptor-relative removal and atomic state writes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `outcome_archive_dirs`                                                             | Descriptor-relative directory walk that creates, syncs and validates each private path component, and returns the descriptor it validated                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_archive_report`                                                           | Bounded run report shape, closed status vocabulary and the operation a report belongs to                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `outcome_archive_report_builders`                                                  | The dry, unsettled, unfinished and post-work-failure builders, each taking its clock at the boundary                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_archive_settled`                                                          | Building one settled run's report, classifying its status and testing whether retention still owes work                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `outcome_archive_report_fields`                                                    | The shared report fields both settled-report builders derive from one store view                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `outcome_archive_events`                                                           | One bounded metrics event per timer firing: `archive_run` for an archive firing and `retention_run` for a retain firing, with the same fields                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `outcome_archive_codec`                                                            | Stable JSON rendering of one run report                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `outcome_archive_exit`                                                             | Mapping a run status to the process exit code a timer records                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `outcome_archive_state`                                                            | The retention-floor rule and the state writers, including the pending fallback record and the removals a crash could not record                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `outcome_archive_cli`                                                              | The `build-limits-outcome-archive` timer-facing command and its `retain` mode                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `outcome_archive_bench`                                                            | Bounded-memory archive benchmark behind `make outcome-archive-bench`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `nonblocking_child`                                                                | Non-blocking helper-process pipes and bounded child reaping for supervisor-loop work                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_queries`                                                                  | Statistics child execution and non-blocking managed-server generation reads                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `outcome_window`                                                                   | Bounded immutable payload ledger for open statistics windows                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `outcome_ports`                                                                    | Domain-owned protocols and result types for statistics, server generation and storage                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `outcome_recorder_types`                                                           | Immutable recorder events, outputs and typestate values                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `outcome_recorder_correlation`                                                     | `TimingEvidence` and `timing_evidence`, the correlation group one launch's row carries                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `outcome_recorder_outputs`                                                         | Pure construction of outcome events, records and window summaries from one launch                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_recorder_effects`                                                         | Joining reducer and port effects, closing a terminal ticket, and the two typestate projections                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `outcome_recorder`                                                                 | Pure quiet-point reading sequencer and attribution state transitions                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_recorder_reading`                                                         | Validates terminal readings, updates baselines and schedules bounded retries                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `outcome_recorder_driver`                                                          | Executes statistics-port commands and returns effects to the supervisor                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `outcome_process_sampler`                                                          | Bounded control-group inspection and per-process metadata caching                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_sampling`, `outcome_recorder_sampling`                                    | Sampling cadence, failure back-off and pure recorder sample folding                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `outcome_sightings`, `outcome_shell_keys`                                          | In-memory child matching, and privacy-safe supervisor key and generation-digest assembly that supplies the store salt once it arrives                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `outcome_resources`                                                                | Helper-reaper and store-writer ownership, with a non-blocking fault path and a bounded shutdown path                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_shell_stats`                                                              | Bounded, privacy-safe counters for the optional recording status section                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `outcome_shell_dependencies`                                                       | The optional collaborators an enabled outcome shell accepts: environment, writer, statistics, server, reaper and wall clock, each defaulting to `None`; the fields are the shell's intended test seams                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `outcome_shell_status`                                                             | Returns the retention document an operator reads, reporting `snapshot_unavailable` when the read fails; called by `supervisor_outcomes.OutcomeShell.retention`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `drain_loop`, `drain_metrics`                                                      | Paces drain-fault retries; observes drain progress without exit authority                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `drain_summary`                                                                    | Decides when a repeated drain success still deserves its own record                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| Module                                                                             | Responsibility                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| ---                                                                                | ---                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |

_Table 2: Package modules._

Four seams let a test replace one resource boundary without a live host.
`OutcomeDependencies` groups the optional collaborators the enabled shell
accepts — `environment`, `writer`, `statistics`, `server`, `reaper` and
`wall_clock` — and each defaults to `None`, meaning the shell builds its own.
`OutcomeRecorder` takes two callables of its own: `wall_clock`, which stamps
the moment a port result became known so a reading's evidence and the recorder
share one time source, and `generation_digest`, which turns the server identity
the port read into the salted correlation key a row carries. The digest seam is
a callback rather than a captured value because the store salt arrives
asynchronously; a shell without one states no generation rather than an unkeyed
one. `PeerServerProcess` accepts a `generation_port` that returns the server
identity directly, which is how a test proves a generation-change refusal
without a restarting process. `predict.accounting.HistoryLoss` is the value,
not a seam: it records what closed history an extraction could and could not
see, so a test can state an active-only read, a failed inventory or a retention
floor without constructing a store.

Outcome recording is a shell around those decisions. `supervisor_placement`
calls `outcomes.launched` only after `Groups.release` succeeds. For an emptied
scope, `group_recovery.empty_groups` captures its cache and exit facts before
`Admission.group_emptied` removes the group, applies the admission effects, and
only then calls `outcomes.emptied`. `supervisor_polling.poll_services` polls
the shell after server, pool and cache work. Its one-second quiet-point gate
uses admission counts and the recovery barrier; statistics and generation
probes return without waiting, and the writer accepts immutable rows through
its own bounded queue. `OutcomeShell.close` cancels and reaps a pending helper
within the shutdown bound. The disabled shell creates no process, socket,
thread or store. A fault in a loop-called shell method (`launched`, `emptied`,
`on_tick` or `close`) disables recording for that supervisor lifetime without
changing admission. `describe` is a read-only status query rather than a loop
boundary: a failed snapshot reports
`{"enabled": False, "reason": "snapshot_unavailable"}` for that read and leaves
recording running.

`supervisor_outcome_setup.disabled_description` is the single constructor for
the fixed disabled status used by failed startup and runtime fail-closed paths.
Keep it scoped to that public outcome-recorder status; it is not a general
status redaction or error-reporting helper.

`nonblocking_child` is the supervisor loop's only sanctioned helper-process
mechanism. Its live query pipe uses the reserve in
`descriptor_budget.DESCRIPTOR_RESERVE`.

`config_mode_keys` holds the one configuration rule that depends on which keys
the operator wrote rather than on the values the supervisor ended up with.
`config.py` keeps the range checks over a finished configuration and sits at
the module-size ceiling, so the written-key rule lives beside it and returns
its message instead of raising. `foreign_key_error` first delegates the
retention and recording checks to `config_retention.reject_written_keys`. It
then looks at the cache mode: an unknown mode and `direct` yield no error here
(the mode validator owns the unknown mode's message, and `direct` owns no keys
to clash with). For `sccache` and `kache` it returns an error naming a written
key that belongs to the other backend and the mode that key requires.
`config.from_mapping` calls it before range validation and turns a message into
a `ConfigError`. Add a setting that only one cache mode can use to `_MODE_KEYS`
there, not to `config.py`.

## 5. Admission core

`Admission` holds the queue, the admitted `Group` records and the flags
`cached` and `healthy`. Each event method updates the state and returns effects
in the order the caller must carry them out:

- `submit(request_id, *, cacheable=True)` queues a request.
- `token_arrived(token)` admits the head of the queue, or returns the token if
  nobody waits. `ServerWatch.cache_allowed` is read at that point, so a token
  that waited through a recovery is never composed with a stopped cache.
- `launch_failed`, `cancel`, `leader_exited` and `group_emptied` move a group
  through `RUNNING`, `DRAINING` and, for a cached group that ended abnormally,
  `SERVER_DRAIN`.
- `release_drained(groups)` releases exactly the `SERVER_DRAIN` groups a
  drain decision selected, oldest first, for the surplus after attributing
  visible work to the cached groups that can still own it; a token covering
  work beyond that capacity stays held. `server_release.releasable` holds the
  capacity rule:
  `released = max(0, len(draining) - max(0, active_compiles - other_owners))`,
  where `other_owners` counts cached `RUNNING` groups and cached `DRAINING`
  groups whose ending may have orphaned work. A clean draining exit covers
  nothing, and an uncached group never reaches the server.
- `health_failed()` refuses queued requests, terminates running groups and
  emits `Shutdown` once they have drained.
- `begin_closing()` is the graceful stop. It sets `closing`: no token is
  requested, a token already on its way is returned, no group launches and none
  is terminated, and requests that wait or arrive stay queued. Once the last
  group has emptied, `_maybe_shutdown` refuses what waits as `restarting` and
  emits `Shutdown`; a request submitted after that point is refused at once.
  `healthy` stays true throughout, so the immediate stop can still escalate.

`Admission.counts()`, `tokens_held()` and the `admitting` and `winding_down`
views come from the `Gauges` mixin in `admission_state`, which keeps the
read-only accessors out of the decision logic. Only `Admission` owns the
outstanding token request, decides demand and builds queue notifications.
`counts()` returns a frozen `Counts` snapshot without identifiers.
`tests/test_admission.py` drives the core with a Hypothesis
`RuleBasedStateMachine` against a model pool and a model server, checking token
conservation, that waiting requests hold nothing, that tokens return only after
emptiness, that server work never exceeds cached tokens, and that nothing
launches while unhealthy. The same module pins the import boundary: `admission`,
`effects` and `attributes` import no wire, framing, reply or request module.

### 5.1. Queue order and priority

`admission_selection` owns who takes the next token. `choose` is a pure
function of the queue, the preferred set and the bypass counts; `Priority`
holds that state, and `Admission.token_arrived` asks `Priority.take` instead of
popping the head. With `max_bypass = 0`, the default, it always pops the head,
so queue order is unchanged. Otherwise the oldest preferred request is promoted
only when every request ahead of it has been overtaken fewer than `max_bypass`
times, and each overtaken request's count rises by one. A request at the bound
therefore stops all later promotion, which gives RFC 0002's Q3 and RFC 0001's
L2; ADR 017 has the induction.

`buildlimits.priority_class.classify` translates the wire values `argv`, `env`
and `cwd` into immutable `priority_policy.CompileFacts`. Unreadable arguments
yield no positive evidence. Only `priority_policy.decide` combines these facts
to identify proc-macros, build-script binaries and confined stdin probes. Other
request adapters can reuse this rule without parsing rustc flags. `Pending`
classifies once when it is recorded, so the class is always available to
metrics and status, and `supervisor_accept` passes it to
`Admission.submit(preferred=...)`. `config_priority` derives the bound from
`admission_priority` and `priority_max_bypass`. Recording never reads back into
admission: the only path from a class to the queue is the `preferred` flag. Any
later producer of that flag, such as the timed-build class of issue 71, reuses
`Priority` and its proof; see section 11.6 for the model.

These helpers stay private to their callers. `config._typed_settings` converts
only supplied keys before mode validation. `Supervisor._cache_wiring` shares
the selected adapters between the watch and recovery. The status builder
`_admission_document` combines readiness counts and the queue class split.

`rustc_options.VALUE_OPTIONS` records the operand boundaries shared by the
priority classifier and outcome key normalization. Each consumer owns its own
semantics. A probe requires a single stdin input after consuming option values,
so a search path such as `-L -` cannot supply that input. Unrecognized options
leave the request ordinary. Repeating `--crate-name`, `--out-dir` or `-o` also
makes the entire request ordinary, even for a proc-macro. Both `--crate-type`
and `--emit` may repeat.

The status builder counts classes from the same queue rows it displays. For
stdin feature probes, `priority_outputs.confined_outputs` checks the
destinations collected by the compiler adapter. It uses only the supplied paths
and working directory. Both `--out-dir` and `-o` destinations must stay within
`OUT_DIR`, except that `-o -` explicitly discards output to standard output.
Explicit output paths in `--emit` are destinations too. A probe that names an
emission path outside `OUT_DIR` remains ordinary.

## 6. Supervisor shell

`Supervisor.serve` runs one `selectors` loop. Registered descriptors carry a
tag that `_dispatch` matches: `"listener"`, `"pool"`, `("conn", request_id)`,
`("errors", group_id)` and `"signals"`. Each tick escalates overdue
terminations, notices emptied scopes, polls the cache while any group is in
`SERVER_DRAIN`, checks that `/dev/guild` is still the device it opened, and
refreshes the cache's reachability.

`Supervisor` delegates construction of the cache watch and recovery machine to
`supervisor_wiring.watch_and_recovery`. It builds one shared `RetainedDrainAge`
and one `cache_recovery.Transaction`. `CacheRecovery` owns the transaction cell
and is its only production writer, publishing immutable `recovery_policy.State`
snapshots through `Transaction.commit`. Replay tests supply their initial
snapshot to the transaction constructor. Effect fakes are injected when the
driver is constructed. The driver owns the mutable retained-drain clock. The
watch receives only elapsed-time and invalidation callbacks. The watch and
driver share `RecoveryInputs` to read admission counts, drain faults and root
visibility. The probe's `DrainState.recovery_observation` returns immutable
`DrainEvidence`. `RecoveryInputs.observe_drain` reads the classification and
zero-root proof together from that value. The watch uses the current
transaction snapshot and one `StarvationReading` to call
`recovery_outlook.project`, then reads the pending flag without calling the
driver or rendering status. The read-only `RecoveryView` owns status projection
over a transaction snapshot, shared inputs and an explicit monotonic reading;
production status and command paths use `CacheRecovery.view`.
`CacheRecovery.request` returns a typed acceptance outcome, and
`recovery_command.request_status` projects the wire response afterwards. Fault
text stays raw in internal projections and is escaped once by the status
renderer. Root verdicts return their next clock value explicitly. The outcome
quiet gate also reads the current state without changing it. The watch's
`cache_allowed` bound method is installed on admission in the same composition
root.

`recovery_policy.State` and `Plan` describe one transaction snapshot and the
single operation selected for a poll. `Accepted`, `Pending` and `Failed` are
the typed feedback variants, combined as `Result`, consumed by
`recovery_policy.completed_state`. A `Plan` marks retained-drain age
observations with `record_drain`; the driver applies only that requested clock
update. `recovery_policy.restore_failed` schedules a failed barrier restoration
and returns its reportable failure. The policy reuses `recovery_starvation` and
`recovery_roots`, while `CacheRecovery` executes the selected manager and
barrier effects. The cache adapter converts the raw stopped-and-empty response
through `cache_accounting.accounting_fact`; `recovery_policy.accounting_result`
accepts only its typed evidence. The ownership and transition boundary is
recorded in [ADR 028](adrs/adr-0028-recovery-policy.md).

Start-up takes a singleton lock and passes the restart barrier:
`startup.drain_slice` terminates every scope under the compilers slice and
waits for it to empty, because a crashed supervisor's tokens return to the pool
while its compilers may still run. `ServerWatch.drain_orphans` then requires
the managed cache to be accounted stopped and empty, or raises
`StartupAccountingError`, which `service.main` turns into exit status 2. Just
before that, `cache_quiesce.quiesce_live_cache` stops a cache the manager
reports live: start-up holds the singleton lock and has terminated every
compiler scope, so no admitted group can use it. It writes the barrier, queues
the stop and polls `accounted_drain` for up to 45 seconds; it never reads a
count or an idle CPU as proof, and it leaves the barrier for
`reclaim_after_accounting` to retire. A stopped cache that holds processes, a
state the manager cannot report and a stop that does not complete all still
reach `drain_orphans` or fail start-up with exit 2. On success the supervisor
opens the pool and listener, then sends `READY=1`.

Signal handlers only record intent. `SIGTERM`, which `systemctl stop` and
`restart` send, calls `request_graceful_stop()`; `SIGINT` calls
`request_stop()`. The loop honours the record before it dispatches each ready
descriptor and on every tick, so every admission change stays on the event-loop
path and a token that is ready in the same cycle as the signal is returned
rather than launched. A graceful stop calls `Admission.begin_closing()` and
sends `STATUS=` to the manager; `settle_graceful_stop` opens the recovery
transaction when only `SERVER_DRAIN` groups remain, and `settle_token_request`
returns a token the pool reader took for a request nobody will launch before
the process exits. An immediate stop still refuses the queue as `unhealthy` and
terminates the running groups; it works after a graceful stop has begun. The
exit status is 0 for both orderly stops. Children end through `SIGCHLD`
delivered by `signal.set_wakeup_fd`, and `Groups.reap` collects them with
`waitpid(WNOHANG)`. `cgroups.is_populated()` reports an empty group only for
`ENOENT` or `ENODEV`; any other read error raises, so an unreadable scope is
never taken as drained.

If `Groups.place()` fails, `supervisor_shutdown.fail_placement()` calls
`honour_stop_request()`, which handles `honour_graceful_request()` and any
pending immediate stop before applying the admission failure effects. A
graceful stop makes `Admission.launch_failed()` refuse the request as
`restarting`; the handler clears `entry.exec_error` so `Requesters.refuse()`
preserves that retry reason, and the token returns once. Without a stop, the
failure remains `launch-failed`. A pending immediate stop is consumed before
the failed placement can emit `Shutdown`: `SIGINT` refuses queued requests as
`unhealthy` and prevents adapters from retrying the failed placement.

### Reporting a long stop

`stop_watch` holds the pure schedule: `StopBounds.from_drain_timeout()` derives
the slow bound (one drain timeout), the blocked bound (five) and the report
interval (`min(60, drain / 2)`) from the one configured drain timeout, and
`StopWatch` keeps the start and the next report time. `stop_bounds` supplies
the blocked-stage factor and maximum repeat interval.
`tests/test_stop_bounds_contract.py` checks the schedule against the configured
drain timeout and adapter patience. Both stop modes start the watch and notify
the queue from `supervisor_shutdown._begin_stop`. Its callback counts ordinary
notification exceptions by class, so a failed notification does not prevent
later attempts. Each class produces a `notify` failure count. An ordinary
exception while writing the initial graceful-stop line is recorded as
`publish`. The supervisor delegates each tick to `stop_report_wiring.tick`.
After accounting succeeds or raises an ordinary exception, the supervisor
attempts stop progress while the watch has started and `exit_status` is unset.
If accounting failed, the drain loop receives that same exception even if the
progress attempt also fails. This boundary includes the state check and sink
binding. If either fails, `record_journal_failure` attempts the same bounded
warning through the supplied journal writer without trying to bind the metric
writer again. Process-level interrupts propagate.

`stop_report_wiring.report_port` binds a `ReportPort` for one event-loop turn.
Use this port only for staged broadcasts and stop reporting. It supplies the
watch, clock, admission counts reader, queue and notification callable. Rebind
it for each use so a later report sees the current queue. The port cannot
release tokens or terminate groups. The separate `ReportSinks` supply journal
and metric writers. The metric callable `Supervisor.emit_metric` returns the
sink's acceptance result after attaching admission gauges. An unexpected
ordinary fault dispatching a report produces a bounded `publish` diagnostic.
Queue position updates use a separate read-only stage callable in
`effect_dispatch`. They neither claim a report nor construct its sinks.

`supervisor_stop_report.report_due(port, sinks)` claims the schedule and
dispatches the due stage to two adapters. `stop_report_policy.waiting_line`
formats the line. For each reportable stage, `priority_for` looks up the
`stop_progress` rule in `journal_priority` so the line and metric use the same
priority. The publication adapter calls that formatter, attempts both sinks and
records bounded failures. Then `supervisor_requests.notify_stage` broadcasts
the stage and counts delivery failures by exception class.
`stop_report_publication.FailureBoundary` catches ordinary exceptions from each
sink independently. An explicit `False` metric result becomes a
`MetricRejectedError` diagnostic. Each report failure is recorded without
replacing the original accounting error. Status reads the stage without
claiming the report and shows `none` outside a stop. No report terminates a
group or sets an exit status.

`supervisor_requests.notify_waiters` sends `Queued(position, stage)` to each
queued adapter. It requires a failure callback and passes it each ordinary
exception class without retaining the error. `Requests.notify` uses
`timeout=0.0` for these replies so a stalled adapter cannot delay reporting or
other queue progress. `Heartbeat.queued(position, stage)` refreshes the
position and names the stop in heartbeat lines. When `waiting_for` is `None`,
`Heartbeat.tick()` uses the stored waiting reason. An ordinary frame clears the
previous stop reason
([ADR 018](adrs/adr-0018-bounded-supervisor-stop-reporting.md)).

Failed-reply cleanup uses `supervisor_requests.cancel_failed(requests, state)`
to cancel a cohort and return effects for the supervisor to apply. It delegates
admission changes to `admission_cancellation.cancel_many`, which mutates the
admission queue and group cancellation state, then returns termination and
queue-notification effects. Keep ordinary disconnects on the scalar
cancellation API; batch failed replies before processing another compiler-pool
event so surviving positions are published once.

## 7. Launching a compiler

`Groups.place` builds a `launch.LaunchSpec` and calls `launch.spawn_held`,
which forks a child that waits on a barrier pipe. The supervisor starts a
transient scope for the child's PID and waits until `/proc/PID/cgroup` names
it, because `StartTransientUnit` returns before the move. Only then does
`Groups.release` let the child continue. In the child,
`launch._become_compiler` disables the inherited wake-up descriptor, closes
unrelated inherited descriptors, applies the relocation plan within the
reachable hard `RLIMIT_NOFILE`, then applies the caller's attributes.

When the fork or pipe set-up fails, `launch.spawn_failure(spec, error)` builds
the diagnostic that is logged and refused to the caller. It is bounded and
path-free: it reports the program's base name only (never the executable's
directory), the stage (`spawn`), the errno and the soft and hard
`RLIMIT_NOFILE` values, which is what tells descriptor exhaustion from a
missing program.

While the child waits, `Groups.place` also calls `OomRanker.rank` for its pid.
The child's `oom_score_adj` is raised to `compiler_oom_score_adj` (default 800)
so the kernel's OOM killer prefers a compile to the supervisor and the cache
server, which run at the user manager's floor of 100. The score is inherited by
everything the compiler forks. The write is never fatal: a failure returns
`False`, is journalled once per supervisor process, and is passed to the
ranker's `failure_observer` every time, with two arguments: the bounded reason
(`failure_reason`) and the running count of refusals. `OomRanker` takes its
`log` writer as an argument, and `warning_ranker()` builds a ranker whose
writer logs at warning, so no writer is bound at import. The supervisor wires
the ranker's `failure_observer` to the `oom_rank_failure` metric, which carries
them as `oom_rank_reason` and `oom_rank_refusals`. A cache-miss compile run by
the sccache server is not a descendant of the child and keeps the server's
score; see [ADR 016](adrs/adr-0016-oom-rank-for-admitted-compiles.md). The
`/proc` the score is written through is the ranker's `proc_root` field, so a
test injects a stand-in directory instead of patching module state. A placement
test that reports a made-up pid must use one above the kernel's largest
`pid_max` (2**22), so the real `/proc` can never hold it.

`relocation.relocation_plan` is pure: it validates the source-to-target
mapping, places descriptors directly, and parks at most one cycle source in the
lowest free non-target slot (`_park`). Setup failures travel through a
close-on-exec error writer as a bounded ASCII message naming the stage, errno
and descriptor counts, never argument or environment values.
`attributes.plan_attributes` refuses a request that needs higher priority or a
soft limit beyond the supervisor's hard limit; the child never falls back to
the supervisor's own attributes.

### 7.1. The cache backend seam

A cache backend is what turns the bare compiler invocation into the one the
group runs. `buildlimits.cache_backend` defines it as two protocols, and
`buildlimits.cache_backends.select` is the single place a `cache_mode` string
becomes an adapter. Composition sites receive a `CacheBackend`, so a setting
the root forgets to pass is invisible there; `tests/test_cache_backends.py`
exists to catch exactly that, by driving `select` with a non-default setting
and asking the adapter what it would actually run.

Two readers hold a mode string rather than a backend, because the value they
judge crossed a boundary before an adapter was built: `ServerWatch` keeps
`cache_mode` beside its `backend`, and the recovery modules (`recovery_reclaim`,
`recovery_outlook`, `recovery_starvation`) take one as an argument. They ask
`buildlimits.cache_modes.is_detached_mode` instead, which is the `ModeFacts`
row projected by the same table `select` reads, so the two answers cannot
disagree - but a new conditional added here must decide deliberately which form
it is given.

`CacheBackend` is what admission needs: `compose(argv, env)` returns the
composed vector and environment, `is_reachable()` answers health,
`fallback_notice()` words the line an uncached build sees, `name` provides the
journal and status wording, and `in_scope_work` states the capability.
`DetachedCacheBackend` adds the lifecycle only a detached backend has:
`accounted_drain`, `drain_observation`, `stop`, `start` and the `unit` a
refused control verb must name. `drain_observation` returns a
`DrainObservation`: a live service's visible compiler trees, or the verified
stopped-and-empty proof. `accounted_drain` keeps the stricter startup and
recovery meaning and refuses a live service. `DirectCache` implements the first
with no cache and `ManagedSccache` implements both; `Kache` implements only the
first, and its absence from the second is the type-level statement that an
in-scope cache has no managed service to drain or stop. The drain, quiesce and
recovery paths annotate `DetachedCacheBackend`, not `ManagedSccache`, so that
statement is enforced by the type checker: one of them reaching for a member
only the sccache adapter has would fail `make typecheck`.

`ManagedSccache` takes a keyword-only `root_counter`, default `None`, which
resolves `proc_trees.count_children` at call time. It is the seam a test or a
wiring caller uses to supply a scripted visible-root count; production leaves
it unset. `sccache_cgroup.live_roots` reports an unreadable live root count as
`LiveCacheWorkError(roots=None)` rather than as zero, and
`sccache_cgroup.require_drain_properties` rejects an incomplete `MainPID`,
`ControlGroup` or `ActiveState` snapshot with `ValueError`.

`server_drain.release_drained_tokens` runs once a second while a token waits in
`SERVER_DRAIN`. The poll is split: `drain_decision` reads `drain_observation`
and asks `server_release.releasable` which groups the reading covers, writing
nothing; `DrainDecision` carries those groups, so the command applies exactly
that selection through `Admission.release_drained`, `DrainMetrics`, the journal
and `ServerWatch.drain`, the explicit `DrainState` that carries the retention,
retry and guidance fields. The command takes one `DrainState` and one
`DrainCommandPorts` bundle, which `ServerWatch.release_drained_tokens`
assembles. Each bundle field is a narrow protocol from
`buildlimits.drain_ports`: the cache probe, the admission ledger, the metrics
and journal ports, the clock, the retained age, the probe observer and the
pending-recovery callable. `ServerWatch` holds no forwarding bound method,
property alias or `ClassVar` binding for the policy. The status predicates live
in `buildlimits.drain_status` and take a `DrainState` plus the pending-recovery
callable; the status document and the recovery wiring call them explicitly. A
reading that still leaves tokens held records the live-work fault with its root
count for the trigger; a failed reading records its own kind and backs off. A
release journals the observed roots and owners, and emits
`server_drain_released`. `drain_guidance.retention_message` and
`drain_guidance.release_line` build that wording; both distinguish a verified
stopped-and-empty proof from a live reading with visible compiler roots, and
neither performs I/O.

A failed reading is reported by `drain_faults.record_fault`. It records the
fault kind on the `DrainState`, writes the fault line once per wording change,
and after `DRAIN_FAILURE_LIMIT` consecutive failures installs the operator
guidance for the backoff of `DRAIN_RETRY_SECONDS`. The report takes a
`DrainFaultPorts` bundle with only the clock, journal and pending-recovery
callable. A successful retention writes through the same `JournalPort` and
installs live-work guidance immediately. The production adapter is
`journal.Journal`, a write-only port that suppresses only `OSError`, so an
unwritable stream cannot abort a release while any other write failure still
propagates.

`in_scope_work` is the capability the object-holding paths read. `Supervisor`
projects it once into `Admission(cache_detached=...)`, and the `SERVER_DRAIN`
state it gates is likewise read from that value rather than from a mode string,
so a backend that cannot leave work behind cannot reach it.
`kache_guard.guarded` reads the same capability to decide whether the
compilers' slice needs reading for stray cache processes. The start-up quiesce,
`drain_orphans` and the recovery transaction have only a mode string at the
point they run, so they consult `is_detached_mode`; a backend that is in scope
never enters them, because the same table gives that mode `in_scope_work=True`.

To add a backend:

1. Add a row to `MODES` in `buildlimits.cache_modes`, which is the only place
   a mode string is read: it names the backend, says whether its work stays in
   the group's scope and whether it caches at all, and words what its absence
   means. `buildlimits.config` derives the accepted modes from those rows, so a
   mode present in one table and not the other cannot exist. Then add its keys
   to `_MODE_KEYS` so that writing another backend's setting is an error.
2. Write the adapter in its own module beside `sccache.py` and `kache.py`,
   implementing `CacheBackend` and, only if its work can outlive a group,
   `DetachedCacheBackend`.
3. Add one branch to `cache_backends.select`, passing every configuration
   value the adapter reads -- the tests above will notice a dropped one.
4. If the backend can start a cache process inside a group, extend
   `kache_guard`'s executable test to recognize it; the guard is gated on the
   capability rather than the mode for that reason.
5. Record the decision in an ADR and link it from the design documents.

## 8. Wire protocol

Frames are a four-byte big-endian length followed by UTF-8 JSON with `version`
set to `1`. Descriptors travel as `SCM_RIGHTS` on the same `sendmsg` as their
frame. A frame may be at most 8 MiB and carry at most 253 descriptors. `wire`
converts decoded values without coercion, so a boolean is never accepted as an
integer.

| Direction             | Message      | Fields                                                                               |
| --------------------- | ------------ | ------------------------------------------------------------------------------------ |
| adapter → supervisor  | `compile`    | `argv`, `cwd`, `env`, `umask`, `nice`, `rlimits`, `fd_targets`, `label`, `cacheable` |
| client → supervisor   | `status`     | none                                                                                 |
| operator → supervisor | `recover`    | none                                                                                 |
| supervisor → adapter  | `queued`     | `position`, optional `stop_stage`                                                    |
| supervisor → adapter  | `admitted`   | `group`, `cached`, `notice`                                                          |
| supervisor → adapter  | `finished`   | `code`, `signal`                                                                     |
| supervisor → client   | `refused`    | `reason`, `message`                                                                  |
| supervisor → client   | `status`     | `state`, the status document                                                         |
| supervisor → operator | `recovering` | `state`, the recovery transaction document                                           |

_Table 3: Protocol messages._

Ordinary queue frames omit `stop_stage`, which decodes as an empty string.
During a stop the supervisor sends `draining`, `slow` or `blocked`. The status
value `none` denotes normal operation and is never sent as a queue stage.

`framing` receives with `recvmsg`, an exact `CMSG_LEN` ancillary buffer and
`MSG_CMSG_CLOEXEC`. One five-second deadline covers the whole frame. On
`MSG_CTRUNC`, every right received so far closes immediately while the reader
consumes the rest of the frame under the same deadline. Only an initial send
refused with `ETOOMANYREFS`, before any bytes transfer, is retryable
(`DescriptorSendPressureError`); a failure after transfer is final, which
avoids a duplicate admission. The supervisor accepts connections only from its
own user (`SO_PEERCRED`) and treats a readable connection with no data as a
cancellation.

`status_client.exchange` is the shared request-and-reply round trip for the
status and recovery clients: it owns the connection, closes any passed
descriptors, and returns `None` when the supervisor closes without replying.
Each client maps its failures to its own error type.
`request_connections._answer_once` is the matching server-side rule for
unrecorded connections: received rights are released before the reply is built,
and the connection always closes.

## 9. Status, recovery and metrics interfaces

The supervisor takes one monotonic reading for `status.sample` per request. The
resulting `status_snapshot.Snapshot` holds admission counts, the pool
configuration, cache health, waiting requests and groups in ledger order.
Recovery contributes its immutable state and typed outlook for that instant,
using the same frozen admission-count sample as the projection. The status
adapter and projection consume these read models. Admission and recovery remain
authoritative and never consume the rendered document.

`recovery_outlook.RecoverySnapshot` holds `now`, the immutable
`recovery_policy.State` and its typed `Outlook`. Keep it free of JSON keys and
presentation rounding. `status_snapshot.recovery_document` owns that mapping
and is also used by `RecoveryView.describe`, so the status and operator reply
keep the same recovery fields. The sampler converts retained group labels and
directories to `str | None` before constructing `Compiler` read models.

The event loop samples the ledger in one turn. Descriptor enumeration and
optional outcome diagnostics can finish later. These observations do not
constitute an atomic host snapshot. The sampler performs no pool read, manager
query, retry or history scan. It retains only the existing bounded diagnostic
sections and the current queue and groups. Status reuses the latest cache-guard
reading and copies at most 512 process identifiers. It never initiates a slice
scan. Guarded configurations expose `stray_kache_observation_complete=false`
because the existing guard may skip unreadable paths and has no proof of
completeness or freshness. The source is `unavailable` before a guard reading
and `last_guard_poll` afterwards. Empty and partial readings therefore never
promise the slice is clear. Unguarded configurations retain their existing
fields. The guard remains diagnostic and does not participate in readiness or
accounting.

Missing requester metadata leaves the ledger count intact. Unknown start times
and descriptor usage stay null, and failed descriptor enumeration retains its
error number. Disabled outcome sections stay absent. Projection allocates fresh
JSON containers so a consumer cannot edit the next report.

`status.describe` calls `status.sample` and `status_snapshot.project` to build
the status document from the supervisor's own state:
capacity, held tokens, the queue, groups, health, whether the supervisor is
`restarting` (closing for a graceful stop), the last `drain_fault` and its
`drain_fault_kind` (`live_work`, `stopped_populated` or `manager`), the
`descriptors` gauges, the `stop_stage` field and the `cache_recovery`
transaction document. `stop_stage` is `none` outside a stop, then `draining`,
`slow` or `blocked` as the stop progresses. `status._stop_stage` derives the
value from the stop watch, and `status.describe` includes it in the document.

A live reading that leaves a token held records a `live_work` fault naming the
visible roots and the cached groups that could own them; attribution has
already returned every token below that capacity. The automatic recovery
trigger requires the fault and then accepts either the prompt zero-root proof
or the retained-drain staleness proof described below; under sccache the stale
proof is the normal path while a token survives attribution.
`status_render.render` is a pure function of that document, pinned by Syrupy
snapshots.

The status and recovery document commands share `document_cli.document_parser`
for their program name and raw `--json` option. Each command adds its own
operational flags after that common setup.

Admission readiness is a separate, pure classification.
`status_snapshot._admission` passes the supervisor health and closing flags,
one frozen `Counts` ledger snapshot, the immediate `drain_fault_kind`, and the
recovery outlook fields `automatic`, `phase`, `attempts` and `pending` to
`admission_readiness.classify`. The classifier does not inspect cache
reachability or make supervisor calls. It applies this precedence: `unhealthy`,
`closing`, `blocked`, `draining`, `saturated`, then `ready`. Only `ready`,
`saturated` and `draining` set `admission.ready` to `true`.

The `admission` status object publishes `state`, `ready`, a count-only
`reason`, and the `running`, `draining`, `server_drain` and `queued` counts. It
also publishes `queued_gating` and `queued_ordinary`, derived from the priority
classes of recorded requests that remain in the admission queue. Each recorded
entry in the `queued` list carries its `priority` class. The classifier's
`Counts.queued` and the published `queued` value both come from the admission
queue, not `Requests.pending`; the latter may not yet have requester metadata. A
`draining` state means the snapshot shows a current progress path, not that
the path is guaranteed to finish. The classifier is read-only: it never
releases or reassigns a token. A retained server-drain token returns either
from the drain probe's attribution of a live reading or from the transaction's
verified stopped-and-empty accounting; the classifier does neither.

`status_snapshot` is the only owner of the JSON status shape. Its recovery
helper rounds retry, cooldown and opening durations to three decimal places,
clamps elapsed deadlines to zero and preserves a missing opening as `None`.
Keep those presentation details out of `recovery_outlook`, which owns typed
recovery values and timing policy.

The `devhost.buildlimits` provisioning collection and its role live in
dev-env-rocky, which owns host provisioning. That external consumer must use
`build-limits-status --ready` or `.admission.ready` for generic admission
readiness; command success or `healthy` alone is only a process and pool health
signal. Keep `healthy` for health checks, `caching` for cache reachability, and
drain and recovery fields for maintenance decisions.

`cache_recovery.CacheRecovery` is a four-phase machine — `quiescing`,
`stopping`, `accounting`, `restarting` — advancing at most one step per tick.
[ADR 028](adrs/adr-0028-recovery-policy.md) describes how the supervisor
serializes operations. Keep manager and barrier access in the driver. Use
`recovery_policy.plan_tick` to select a plan from an immutable state and
reading. Pass the observed result to `recovery_policy.completed_state` before
dispatching another operation. The watch reads `recovery_outlook.project` and
the outcome quiet gate reads the typed phase directly. Its calls are bounded
and its retries delayed. An automatic transaction whose retained tokens
attribution returned before the stop has lost its premise:
`recovery_policy.plan_tick` detects it in `quiescing` or `stopping`, and the
retirement operation clears the barrier, queues a start (a no-op while the unit
still runs), releases the recovery hold and finishes the transaction, so the
cache is never stopped for work admission no longer holds. The accounting phase
verifies the strict stopped-and-empty proof itself through
`cache.accounted_drain`, because the drain probe can return every token by
attribution while the service is still live; a zero token count is not the
transaction's proof. Both the automatic trigger and the stop guard in
`recovery_starvation` read `Counts.cached_moving`, the running and draining
groups composed with sccache, rather than every moving group. The transaction
denies cache composition while it runs, so the groups it admits cannot be
interrupted by the stop; counting them let a busy queue refill each free slot
before every retried stop and hold the retained tokens indefinitely.
`recovery_starvation.cooldown_after` sets the rest after each transaction:
`RECOVERY_SETTLE_SECONDS` after a clean ending and `RECOVERY_COOLDOWN_SECONDS`,
which outlasts the whole bounded retry sequence, after one that ended with its
restart refused. The transaction document reports the remainder as
`cooling_for`.

The automatic trigger accepts either of two proofs. The prompt proof is a
zero-root reading with nothing cached moving; a live sccache reading of zero
work releases every token, so a retained sccache drain normally cannot show it.
The staleness proof is a retained drain held without a break for
`RECOVERY_STALE_DRAIN_SECONDS`. The machine measures that age itself with
`recovery_starvation.RetainedDrainAge` on its idle ticks and in its accounting
phase, because admission holds no clock. `RetainedDrainAge` and
`recovery_roots.VisibleRootsGrace` both derive from `recovery_clock.RunSince`,
which owns the shared arithmetic: `since` records the start, `reset()` breaks
the run, `record_run(is_running=..., now=...)` starts or breaks it, and
`elapsed(now)` reads it without writing. Each subclass keeps only its own
predicate and name: `RetainedDrainAge.record(server_drain, *, now)` records a
run while the count is non-zero and its inherited `elapsed(now)` reads it;
`VisibleRootsGrace.record(*, is_visible, now)` records a run while an automatic
stop has established a visible root, and `elapsed(now)` reads it. Grace resets
when the drain disappears or a backoff observation finds recovery blocked or
cannot confirm a visible root. The two policies share that arithmetic but keep
separate `since` state, so resetting one clock does not reset the other's
start. The accounting observation retires the age when a transaction releases
the drain, so a drain that returns before the next idle tick starts its own
clock. A retirement that gives up because the restart keeps failing (the
retirement operation) retires the age too. A partial release also restarts the
age for the groups that remain: the trigger cannot identify which token the
reading returned, so a newer drain never inherits an older one's staleness
proof. The age is sound for the remaining token: attribution has already
returned everything below the cached groups' capacity, so a token still held
after the stale limit is covering work no owner can explain.
`recovery_starvation.refusal` decides whether a transaction may open at all,
and refuses only on a faulted manager transport. `blocked` decides whether the
stop must wait, and adds the cached-moving clause. Opening early is safe
because the open transaction holds new compiles off the cache.
`recovery_starvation.proof` names which proof acted (`detached` or `stale`):
the opening is journalled with its reason, which carries the retained age, and
an age-opened transaction adds one to the `recovery_stale_openings` counter of
the `cache_recovery` event.

A long hold that opens no transaction, under the manual policy or with no
request waiting, would leave nothing at warning.
`recovery_guidance.warn_if_stale` covers it. `CacheRecovery` calls it on each
idle tick, before it asks `starvation`. Its pure decision selects one warning
for each unbroken run held for `RECOVERY_STALE_DRAIN_SECONDS` or longer.
`RetainedDrainAge.is_announced` records that the run has been announced, and
the driver updates it from the decision, clearing it below the age limit. It
stays silent when `starvation` would open a transaction, because the opening
writes its own warning, and in a mode that owns no managed server, which has no
recovery to announce.

Status reads the same clauses through
`recovery_starvation.permits_but_for_time`, which asks everything the cooldown
and the staleness proof do not: `recovery_outlook.opens_in` returns `None` when
one of those refuses, `0.0` when `starvation` acts on that reading, and
otherwise the later of the cooldown and the stale remainder. `starvation` and
`opens_in` share the helper so a countdown cannot promise an opening the
trigger would not perform; `blocked` gates the stop, not the opening, and so
has no part in it. `RetainedDrainAge.elapsed(now)` reads the drain's start
without recording it, so describing the machine between ticks moves nothing.
`RecoveryView.describe` adds `automatic`, `opens_in` and `pending` from
`recovery_outlook.outlook`, and `status_render` prints the idle line from
`opens_in`, honouring an explicit `null`, and falls back to `cooling_for` only
for a document without the key. `status.sample` calls
`drain_status.recovery_action` with the watch's `DrainState` and its
`automatic_recovery_pending` callback; the predicate reads the guidance live
from `drain_guidance`: the mandatory text, or the fallback text for a live-work
fault while recovery is pending. A readable live retention is not a failed
check: it sets `drain_fault`, `drain_fault_kind` and the live-work action but
not `drain_attempts`. The action reads as the fallback while automatic recovery
is pending and as the operator command otherwise, so a manual policy or an
exhausted outlook still names who must act. Guidance also appears for a live
count that cannot be read, and for the stopped-populated and manager faults.
`recovery_stop.request_stop(cache, fault_kind)` owns the one refusal that
stands between a transaction and a stop: it raises `SystemdError` without
stopping the cache when the last drain fault was a `manager` transport fault,
because a cache whose state cannot be read must not be stopped, and otherwise
queues the stop. `CacheRecovery.request_stop` delegates to it and the driver
calls that method. The `DrainLoop` internal-error action involves no cache
recovery and stays mandatory. Deferred: shortening

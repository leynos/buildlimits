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
| `make yamllint`              | `yamllint --strict` (1.38.0) over every tracked YAML file; part of `make lint`                      |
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
    participant Pool as LocalPool or Guildmaster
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

| Module                                                                                                                                                                        | Responsibility                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `admission`, `effects`                                                                                                                                                        | Pure state machine: queue, tokens, draining                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `admission`, `effects`                                                                                                                                                        | Pure state machine: queue, tokens, draining                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `admission_selection`                                                                                                                                                         | Pure selection of the next queued request, respecting preferred requests and the bypass bound                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `priority_outputs`                                                                                                                                                            | Check all declared probe destinations against the supplied output directory using lexical path normalization                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `priority_policy`                                                                                                                                                             | Combine immutable `CompileFacts` into a `PriorityClass` without reading compiler arguments, environment variables or paths                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `priority_class`                                                                                                                                                              | Translate compiler arguments and environment into `CompileFacts` for `priority_policy.decide`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `config_priority`                                                                                                                                                             | Validation and effective bypass bound for the admission-priority settings                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `supervisor_accept`                                                                                                                                                           | Uses supplied read and pause callbacks with `Admission`; submits a pending entry with `preferred=entry.is_gating` and returns effects for `Supervisor` to apply                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `admission_state`                                                                                                                                                             | Group lifecycle values; the identifier-free `Counts` snapshot and the `Gauges` read-only views                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `request_disconnect`                                                                                                                                                          | Notices a hung-up requester and releases its connection                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `admission_closing`                                                                                                                                                           | Refuses the queue and signals shutdown when admission ends                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `supervisor_telemetry`                                                                                                                                                        | Defines `SupervisorTelemetry`, the optional metrics, tracer and routine-line ports for `Supervisor` construction.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `supervisor`                                                                                                                                                                  | Event loop that carries out admission's effects                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `supervisor_polling`                                                                                                                                                          | Polls services. `deliver` returns the unassigned grant if permission sampling fails                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `supervisor_signals`, `supervisor_shutdown`                                                                                                                                   | `SIGCHLD` self-pipe wake-up; graceful and immediate stop sequencing                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `stop_report_wiring`, `supervisor_stop_report`, `stop_watch`, `stop_bounds`                                                                                                   | `ReportPort`, stage scheduling and report orchestration                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `failure_boundary`                                                                                                                                                            | Captures the exception class for diagnostics without retaining sensitive messages                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `stop_report_transport`                                                                                                                                                       | Broadcasts staged queue positions and collects delivery failure classes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `stop_report_policy`                                                                                                                                                          | `waiting_line`: counts-only stop wording                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `stop_report_publication`                                                                                                                                                     | `ReportSinks`, independent journal and metric writes, and bounded failure records                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `supervisor_requests`                                                                                                                                                         | Admission cancellation and connection retirement in one `cancel_and_retire_failed` batch                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `admission_cancellation`                                                                                                                                                      | Pure cancellation effect selection; `Admission.cancel_many` owns cancellation state                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `supervisor_outcome_setup`, `supervisor_outcomes`                                                                                                                             | Resource-free disabled shell and failure-isolated recording shell. `is_gate_due(progress, now, next_gate_at)` decides when the baseline gate may fire and replaces `supervisor_outcomes._is_gate_due`: with a baseline it is false until a launch in the attribution window has ended, and then it waits for the later of the recorder's next read and the gate time. `mint_generation()` returns a random 32-character lowercase hexadecimal token per supervisor process, path-free and host-free; `launch_payload(entry, salt, generation)` is the single constructor of a cached launch's `LaunchPayload`, including its `supervisor_generation` |
| `supervisor_wiring`                                                                                                                                                           | Builds the cache watch and recovery machine, including their late-resolved mutual probes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `supervisor_observability`                                                                                                                                                    | Composes cached pressure, periodic gauges and drain observation for existing owners                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `effect_dispatch`                                                                                                                                                             | Effect handlers and their metric and health mappings                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `requesters`, `pending_request`                                                                                                                                               | Connections, queued requests and replies; recorded request data                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `request_connections`                                                                                                                                                         | Unrecorded sockets, received rights and refusals                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `request_validation`, `requester_metrics`                                                                                                                                     | Pure validation over explicit context; terminal metric fields                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `request_state`                                                                                                                                                               | Compatibility re-export of `pending_request.Pending`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `request_observation`                                                                                                                                                         | The metric and journal dependencies one request table reports through                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `descriptor_policy`, `descriptor_budget`                                                                                                                                      | Pure budget arithmetic; OS sampling, retention accounting and status                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `listener_pressure`                                                                                                                                                           | Listener backpressure after accept-time exhaustion                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `groups`, `group_drain`, `group_exec`, `group_recovery`                                                                                                                       | Compiler scopes; terminate, escalate and empty checks; the exec-failure read, written at error priority; consumed-exit recovery                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `compiler_shim`                                                                                                                                                               | Format 9 concrete compiler shim, marker publication and cache-miss OOM ranking through `BUILD_LIMITS_OOM_SCORE_ADJ` and `BUILD_LIMITS_OOM_REPORT`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `compiler_resolution`                                                                                                                                                         | Adapter-side resolution of a rustup proxy to its concrete compiler (ADR 014)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `request_marker`                                                                                                                                                              | Parses and bounds the per-request marker files the shim writes (ADR 014)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `outcome_request_label`                                                                                                                                                       | Pure classification of one request from argv class, exit and shim evidence                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `outcome_recorder_request`                                                                                                                                                    | Reducer path for request-labelled launches, outside the counter window                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `group_compose`                                                                                                                                                               | `LaunchCommand` and `compose_launch`: compose a launch from a label source and a cache backend, reserving the marker; `LaunchCommand.is_labelled` is what `Groups.place` records                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `rank_report_channel`                                                                                                                                                         | Prepares bounded primary and reserve files and returns typed read evidence and failures without logging                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `rank_refusal_parser`                                                                                                                                                         | Pure partial-record parsing into the existing bounded reason vocabulary                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `rank_refusal_reporter`                                                                                                                                                       | Counts through the injected ranker and offers bounded warnings through its constructor-injected sink                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `supervisor_label_polling`                                                                                                                                                    | Handles typed report failures through the label source warning owner during periodic reporting                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `request_labels`, `ranking_policy`, `supervisor_label_setup`                                                                                                                  | `LabelSource` request composition and collection, explicit `Ranking` preparation and polling, and separate recording and ranking-only setup for `supervisor_outcome_setup.build_shell`                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `request_composer`                                                                                                                                                            | Produces request environments and compiler arguments; a marker-free `RankedLaunch` can still carry the ranking shim                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `request_collector`                                                                                                                                                           | Allocates, reads once and removes each labelled group's marker; owns `scope_unit`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `request_fallbacks`                                                                                                                                                           | The shared tally of requests left to the counter window, by closed reason                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `supervisor_placement`                                                                                                                                                        | Admitted compiler placement, terminal scope outcome and stop-mode classification                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `launch`, `launch_setup`                                                                                                                                                      | Held launch child and bounded setup diagnostics                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `journal_success`                                                                                                                                                             | `JournalPolicy`, the one place that says what is summarized, and `Summaries`, which pairs it with the totals                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `summary_totals`                                                                                                                                                              | `SummaryTotals`: placements and ranking totals that `gauges` records carry                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `supervisor_composition`                                                                                                                                                      | Composes the label policy, the rank record or count routing and the admission notice                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_store_summary`, `metrics_store_report`                                                                                                                               | The `outcome_store` record layout, single or summed, and reading both                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `oom_rank`                                                                                                                                                                    | `raise_score` and `OomRanker`: raise a held launch child's `oom_score_adj` before release, never lowering it and journalling a failure once; ADR 016                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `relocation`, `descriptors`                                                                                                                                                   | Pure descriptor placement planner; inherited-descriptor cleanup and plan execution                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `attributes`                                                                                                                                                                  | The caller's umask, niceness and resource limits                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `pool_factory`                                                                                                                                                                | Opens the configured token pool after restart accounting.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `runtime_paths`                                                                                                                                                               | Resolves runtime paths shared by the supervisor and adapters.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `pool_port`                                                                                                                                                                   | Supervisor token-pool contract and grant events                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `local_pool`                                                                                                                                                                  | In-memory capacity and selector wake adapter for one supervisor                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `pool`                                                                                                                                                                        | The token device, read on a thread of its own                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `sccache`, `sccache_cgroup`, `server_watch`                                                                                                                                   | The managed cache's reachability, control-group reads and accounting; `SERVER_DRAIN` release                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `cache_backend`, `cache_backends`, `cache_modes`                                                                                                                              | The backend protocols, the composition root that turns a mode into adapters, and the vocabulary                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `kache`, `kache_guard`, `compiler_argv`                                                                                                                                       | The in-scope cache's composition and health; stray-process reports; leading cache-layer removal                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `server_drain`, `drain_ports`, `drain_status`, `drain_faults`, `server_release`, `settlement_transitions`, `drain_transaction`, `settlement_reporting`, `diagnostic_delivery` | The `SERVER_DRAIN` lifecycle, the narrow ports its command reads, the read-only guidance and root predicates, the fault report and its retry budget, and the attribution rule that selects the groups a visible-work reading releases                                                                                                                                                                                                                                                                                                                                                                                                                |
| `cache_recovery`, `recovery_*`                                                                                                                                                | The recovery transaction, its barrier, reclamation, trigger and guidance                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `cache_quiesce`                                                                                                                                                               | Start-up stop of a live managed cache under the barrier, before the strict accounting                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `bus_properties`, `systemd`                                                                                                                                                   | Validated public-bus fallback for unit queries; transient scopes and unit jobs through `busctl`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `cgroups`, `startup`, `proc_trees`                                                                                                                                            | Control-group reads, the restart barrier, diagnostic process trees and shared `/proc` identity parsing                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `protocol`, `replies`, `framing`, `frame_payload`, `wire`                                                                                                                     | Versioned JSON frames with passed descriptors                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `adapter`, `adapter_*`, `heartbeat`, `rustdoc`, `timing`                                                                                                                      | Cargo-facing entry points, restart handling, signal handling, progress and rustdoc                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `adapter_invocation`, `adapter_retry`                                                                                                                                         | Invocation state and deadline-preserving busy and restart retries                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `lease_fds`                                                                                                                                                                   | Marks rust-cleanup lease descriptors close-on-exec at adapter start-up                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `tracing`, `tracing_export`, `tracing_sdk_export`                                                                                                                             | Bounded spans, the fixed journal schema and synchronous native-journal export                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `outcome_telemetry`                                                                                                                                                           | Maps recorder effects to bounded metrics and spans                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `outcome_replay`, `outcome_replay_scoring`                                                                                                                                    | H2 and H3 report types with their threshold verdicts, and the streaming folds that count their evidence                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `outcome_replay_cli`                                                                                                                                                          | The replay command over the local outcome store                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `predict`                                                                                                                                                                     | Snapshot, predictors, walk-forward harness and the cache-hit comparison report; its domain modules import no file-system, JSON or command module (see §2.3)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `predict.predictors`                                                                                                                                                          | The `Predictor` protocol: predict at one admission moment, learn from a delivered label                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `predict.paths`                                                                                                                                                               | `same_file`: whether two paths name one file, including through a symbolic link                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `predict.dataset_inputs`                                                                                                                                                      | The files a dataset snapshot reads, and whether the output would replace or sit beside one                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `predict.provenance`                                                                                                                                                          | `git_revision`: the commit that tracks the benchmark module, or `unknown` when none does                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `predict.phases`                                                                                                                                                              | The tuning/held-out split, placed between label batches so one reading never straddles the boundary, and the summary of where it fell                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `predict.populations`                                                                                                                                                         | The label populations the evidence gates read: recorded, independent, jointly usable, and the two timing halves that name which evidence a failing gate lacks                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `predict.dataset_journal`                                                                                                                                                     | The dataset command's journal lookback option and its best-effort provenance note                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `predict.render_tables`                                                                                                                                                       | The held-out comparison, calibration, ablation and origin tables in the prediction report                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `predict.render_sufficiency`                                                                                                                                                  | The report's data-sufficiency block: the denominators, admission coverage, withheld labels, the per-generation label-loss breakdown and closed-history loss a reader judges the scores against                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `predict.report_blocks`                                                                                                                                                       | The frozen `ReportData` value and `report_data`, which split a report document's `data`, `stats`, `source`, `journal` and `diagnostics` blocks; read by `render_sufficiency` and the other renderers                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `predict.snapshot_clock`                                                                                                                                                      | The chronology rules a snapshot must satisfy: verified label times in append order, and no label before a decision the file already recorded                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `predict.sufficiency`                                                                                                                                                         | The evidence-sufficiency decision: the population counts the gates are read against, the closed status vocabulary, and `evidence_status`/`has_evidence`; shared by the evaluation and its renderer                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `predict.timing`                                                                                                                                                              | The per-event audit: the closed exclusion vocabulary, duplicate and conflict classification, the scored and uncorrelated counts, and `exclusions`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `predict.observer_accounting`                                                                                                                                                 | Bounded recorder counts from the journal, with appends counted apart from compactions and seals, and omitted outcomes counted by cause                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `outcome_record_time`                                                                                                                                                         | The canonical UTC text with a trailing `Z`, its strict parser, and the sentinel that separates an absent optional timestamp from a corrupt one                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `outcome_record_timing`                                                                                                                                                       | Version 5 timing fields, the bounded correlation tokens, and `bounded_token`, `valid_evidence` and `valid_fields`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_evidence`                                                                                                                                                            | Covered history span and the sample limits every replay verdict states                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `utc_text`                                                                                                                                                                    | The system wall clock as aware UTC, re-exporting the canonical text helpers from `utc_format`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `utc_format`                                                                                                                                                                  | Pure canonical ISO 8601 UTC text with a trailing `Z`, and its parser, with no clock reads                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `retry_notice`                                                                                                                                                                | The bounded line a command writes when it retries an unsettled reading                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `toolchain_env`                                                                                                                                                               | Filesystem-only compiler lookup, loader-path repair and public `locate_executable` helper                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `rustc_query`, `rustc_query_grammar`, `rustc_query_workspace`, `rustc_cargo_probe`                                                                                            | Public dispatch and normalization; rustc argument grammar; wrapper identity; Cargo stdin grammar                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `service`, `service_readiness`, `config`                                                                                                                                      | The supervisor entry point, `READY=1` and `STATUS=` notifications, and settings                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `config_mode_keys`                                                                                                                                                            | `foreign_key_error(values)`: the written-key rule for settings that only mean something under one cache mode or recording state; `config.from_mapping` runs it before range validation and raises `ConfigError` with the message it returns                                                                                                                                                                                                                                                                                                                                                                                                          |
| `config_retention`                                                                                                                                                            | Retention settings, the `RetentionRule` alias and `retention_rules(header_floor)`; the old module-level `RETENTION_RULES` tuple is gone                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `config_values`                                                                                                                                                               | Type coercion from parsed TOML values to supervisor field types                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `status`, `status_client`, `status_render`, `status_cli`                                                                                                                      | The status document, its transport, rendering and command                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `status_sections`                                                                                                                                                             | Reading an optional nested status section, treating an absent or malformed one as empty                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `status_render_retention`                                                                                                                                                     | The retention line of the rendered status, naming the same bounds as the archive report                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `status_render_outcomes`                                                                                                                                                      | The optional cache-outcome section of the status summary: bounded counts and closed reasons only, with no attempt, generation, path or cache key                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `admission_readiness`                                                                                                                                                         | Pure admission-progress classification from health, ledger counts and recovery outlook                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `document_cli`                                                                                                                                                                | Shared raw `--json` parser for status and recovery document commands                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `recover_client`, `recover_cli`                                                                                                                                               | The recovery request and the `build-limits-recover` command                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `metrics*`, `journal`, `journal_native`                                                                                                                                       | Metric vocabulary, periodic gauge accumulator, native journal queries and reports                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `metrics_priority_report`                                                                                                                                                     | Finished request counts and wait percentiles grouped by priority class, when the window includes classified requests                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `journal_policy`                                                                                                                                                              | Which supervisor lines are written, and at which syslog priority                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `journal_priority`, `metric_priority`                                                                                                                                         | The pure table of fault, recovery and archive states and the syslog priority each is written at; `metric_priority` reads it, and it reads no environment                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `journal_stream`                                                                                                                                                              | Whether a stream is systemd's journal stream, and `line_prefix`, which turns a priority into the leading `<N>` only there                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `unit_faults`, `status_render_units`                                                                                                                                          | Failed `buildlimits-*` units and pending jobs read from the user manager through `busctl`, and their lines in the status text                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `outcome_vocabulary`                                                                                                                                                          | Closed cache-outcome and reading-reason vocabularies                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_stats`                                                                                                                                                               | Pure parsing of supported sccache statistics into validated counters                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_attribution`                                                                                                                                                         | Pure whole-window classification of labelled sccache counter windows                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_footprints`                                                                                                                                                          | Approved sccache counter footprint table and the composition rules that accept a window delta                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `outcome_gate`                                                                                                                                                                | Pure quiet-point decision for starting an outcome statistics reading                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `json_values`                                                                                                                                                                 | Pure JSON object and non-negative integer validators shared by boundary adapters                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `outcome_key`                                                                                                                                                                 | Pure, salted compile-request identity with local paths hidden, and `generation_digest`: the salted correlation key over `(invocation, pid, starttime)`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `outcome_key_arguments`                                                                                                                                                       | Canonical compiler arguments and selected Cargo environment for key digests                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `outcome_parser`                                                                                                                                                              | In-memory sccache 0.14 Rust-parser prediction used for H3 evidence                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `outcome_record_format`                                                                                                                                                       | Typed outcome records and format-specific field validation                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `outcome_record_key`                                                                                                                                                          | Path-free cache key and toolchain-identity validation shared by the encoder and decoder, and the optional generation-digest shape check                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `outcome_record_lines`                                                                                                                                                        | Bounded JSON Lines scanning that turns a document or one raw row into parsed values                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `outcome_record_encode`                                                                                                                                                       | Deterministic JSON Lines encoding for cache-outcome store values, in the shape its document version holds                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_record_codec`                                                                                                                                                        | Strict JSON Lines decoding for cache-outcome store values                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_records`                                                                                                                                                             | Public record API and pure age, count and byte compaction                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_store`                                                                                                                                                               | Queue and worker plumbing for the non-blocking writer; bounded result reporting                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `outcome_store_state`                                                                                                                                                         | The writer's file state machine: compaction and bounded appends                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `outcome_store_read`                                                                                                                                                          | Bounded, read-only snapshot and decode entry point for the cache-outcome store                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `outcome_store_files`                                                                                                                                                         | Private-file primitives: no-follow opens, bounded reads and exclusive temporaries                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_store_io`                                                                                                                                                            | Write-side and durable operations: append, replace, temporary install and rename sync                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `outcome_store_status`                                                                                                                                                        | Coherent active-file snapshots the writer publishes for status and retention reads                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `outcome_store_restart`                                                                                                                                                       | What a restart settles before the first append: a torn tail, an oversized segment, an expired file and a replaced salt domain                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `outcome_store_clock`                                                                                                                                                         | The wall and monotonic clock pair the writer reads together, plus `system_boot_id()`, `system_boottime()` and `BOOT_ID_PATH` for the archiver's guard, with optional `boot_id` and `boottime` providers on `Clocks`; each source returns `None` when unavailable                                                                                                                                                                                                                                                                                                                                                                                     |
| `outcome_store_sealing`                                                                                                                                                       | The writer's sealing transition into a closed segment                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `outcome_store_documents`                                                                                                                                                     | The sequence counter and the segment-metadata document builders, each document replaced atomically                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `outcome_store_tail`                                                                                                                                                          | Backward-chunked removal of an unterminated final row a stopped writer left                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `outcome_store_salt`                                                                                                                                                          | XDG state-path resolution and private per-host salt creation                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `outcome_retention`                                                                                                                                                           | Validated age, byte, record and headroom policy shared by the writer and archiver                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_retention_report`                                                                                                                                                    | Pure effective limits, active-history and retained-history value shapes, with one in-memory measurement                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `outcome_retention_history`                                                                                                                                                   | Combining the closed-history inventory with the active snapshot into one retained view                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `outcome_segments`                                                                                                                                                            | Segment naming and layout derivation only                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_segment_inventory`, `outcome_segment_scan`                                                                                                                           | Read-only, content-free inventory of sealed and archived segments, and the filesystem walk that lists them                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `outcome_segment_sidecar`                                                                                                                                                     | One verified archive or sealed source's sidecar record, with strict validation                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `outcome_segment_state`                                                                                                                                                       | Reading the advisory sequence counter and retention floor                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_segment_gaps`                                                                                                                                                        | Bounded enumeration of the sequences missing from retained history                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `outcome_segment_removed`                                                                                                                                                     | The atomic removal record: renaming the segment's own file makes the deletion and its evidence one step, with reconciliation of a contradicted record and the floor-driven cleanup that retires it                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `outcome_sealed_scan`                                                                                                                                                         | Listing sealed sources and the writer metadata published beside them                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_sealed_trim`                                                                                                                                                         | In-place plain rewrite of one sealed source under a prefix trim, including its marker protocol and metadata repair                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `outcome_sealed_metadata`                                                                                                                                                     | The seal time a sealed rewrite preserves (`sealed_at_of`) and the metadata document that describes the published bytes (`write_sealed_metadata`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `outcome_archive_execute`                                                                                                                                                     | Planning, performing and installing the state of one locked run, leaving the operation choice to the command                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `outcome_archive_persist`                                                                                                                                                     | Installing one completed run's state: the retention floor, then the removal-record retirement it explains, then the report, through `install_state`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `outcome_archive_firing`                                                                                                                                                      | The cross-firing clock decision, the baseline each locked firing records, and the failure context that records it                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_archive_clock_guard`                                                                                                                                                 | Pure clock readings and the wall-versus-boot skew rule that withholds age eviction for one firing                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_archive_clock_state`                                                                                                                                                 | Reading and writing `clock-baseline.json`, naming an environmental read failure apart from an absent or damaged record                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `outcome_archive_retention_plan`                                                                                                                                              | The age and capacity steps one inventory's retention decides, and the causes each eviction names                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `outcome_archive_pending`                                                                                                                                                     | The work a follow-up retention pass must still perform, decided only from values the caller supplies                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_archive_reconcile`                                                                                                                                                   | Settling a sealed source whose archive was already published                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `outcome_archive_allowance`                                                                                                                                                   | Composing a byte allowance with a trim's count and age rules, and pricing the document a plain rewrite emits                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `outcome_archive_cleanup`                                                                                                                                                     | Removal of abandoned temporaries beside the archive and sealed directories, and the removal markers a recorded floor retires                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `outcome_archive_render`                                                                                                                                                      | The plain-text report and diagnostics a terminal or journal reads                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_record_stream`                                                                                                                                                       | Bounded 64 KiB line streaming over plain and XZ sources                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `outcome_history`, `outcome_history_files`                                                                                                                                    | Cross-state history reader, and the private pinned files the streaming readers read                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `outcome_history_settle`                                                                                                                                                      | File identity and a repeated scan, used to detect a store that moved under a pin                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `outcome_history_stream`, `outcome_history_args`                                                                                                                              | Re-iterable, salt-filtered stream over a pinned snapshot and the shared replay and dataset options                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `outcome_archive`                                                                                                                                                             | Choosing the operation and deciding whether its clock reading can be trusted, mapping every fault to a closed report                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_archive_context`                                                                                                                                                     | Shared context and result values for one archive run                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_archive_active`                                                                                                                                                      | Bounded, read-only measurement of the active file for the byte budget, record cap and diagnostics                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_archive_plan`                                                                                                                                                        | Pure retention and repair plan from the inventory, including sealed metadata repairs and stale rewrite markers                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `outcome_archive_summary`                                                                                                                                                     | The plan summary a report carries, kept apart from the planner's own steps                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `outcome_archive_age`                                                                                                                                                         | Which closed history the age rule evicts whole, and which straddling archive it trims                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `outcome_archive_history`                                                                                                                                                     | The active-file snapshot and the retained-history summary the run report carries                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `outcome_active_history`                                                                                                                                                      | The pure active-file snapshot and measured-history construction shared by the planner, writer status and report                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `outcome_archive_budget`                                                                                                                                                      | Logical-byte and record budgets: oldest-first archive deletion, then one straddling trim                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `outcome_archive_sizes`                                                                                                                                                       | Planned entry and retained-store sizes shared by the budget walk and the run report                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `outcome_archive_run`                                                                                                                                                         | Performing one plan entry by entry, with quarantine and completed-work recovery                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `outcome_archive_evict`                                                                                                                                                       | Applying one plan's trims and deletions oldest-first, with quarantine and fault reporting                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_archive_evictions`                                                                                                                                                   | The closed eviction-cause vocabulary and the counters a report renders                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `outcome_archive_retain`                                                                                                                                                      | Bounded follow-up passes and the retention-only operation that never compresses sealed sources; the settled snapshot lives in `outcome_segment_inventory`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_archive_verify`                                                                                                                                                      | Streaming XZ write and verification, and the closed segment-fault reasons                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_archive_trim`                                                                                                                                                        | Prefix-trim policy and the policy-drop measurement a byte allowance composes with                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_archive_rows`                                                                                                                                                        | Decodes one segment's rows, tolerating a torn tail, and walks its records under the closed fault reasons                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `outcome_archive_encode`                                                                                                                                                      | Verified temporary archives and the sidecars that describe them                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `outcome_archive_quarantine`                                                                                                                                                  | Quarantine moves for files an archive run cannot trust                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `outcome_archive_files`                                                                                                                                                       | Per-segment archive, release, heal, trim, delete and quarantine operations; duplicate-sequence reconciliation lives in `outcome_archive_reconcile`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `outcome_archive_replace`                                                                                                                                                     | The replacement marker an archive rewrite leaves until a sidecar describes the bytes that were published                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `outcome_archive_lock`                                                                                                                                                        | The archive lock and the disk-headroom guard for one run                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `outcome_archive_fs`                                                                                                                                                          | Private file primitives: no-follow opens, exclusive temporaries, no-clobber publication, descriptor-relative removal and atomic state writes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `outcome_archive_dirs`                                                                                                                                                        | Descriptor-relative directory walk that creates, syncs and validates each private path component, and returns the descriptor it validated                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_archive_report`                                                                                                                                                      | Bounded run report shape, closed status vocabulary and the operation a report belongs to                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `outcome_archive_report_builders`                                                                                                                                             | The dry, unsettled, unfinished and post-work-failure builders, each taking its clock at the boundary                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_archive_settled`                                                                                                                                                     | Building one settled run's report, classifying its status and testing whether retention still owes work                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `outcome_archive_report_fields`                                                                                                                                               | The shared report fields both settled-report builders derive from one store view                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `outcome_archive_events`                                                                                                                                                      | One bounded metrics event per timer firing: `archive_run` for an archive firing and `retention_run` for a retain firing, with the same fields                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `outcome_archive_codec`                                                                                                                                                       | Stable JSON rendering of one run report                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `outcome_archive_exit`                                                                                                                                                        | Mapping a run status to the process exit code a timer records                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `outcome_archive_state`                                                                                                                                                       | The retention-floor rule and the state writers, including the pending fallback record and the removals a crash could not record                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `outcome_archive_cli`                                                                                                                                                         | The `build-limits-outcome-archive` timer-facing command and its `retain` mode                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `outcome_archive_bench`                                                                                                                                                       | Bounded-memory archive benchmark behind `make outcome-archive-bench`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `nonblocking_child`                                                                                                                                                           | Non-blocking helper-process pipes and bounded child reaping for supervisor-loop work                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_queries`                                                                                                                                                             | Statistics child execution and non-blocking managed-server generation reads                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `outcome_window`                                                                                                                                                              | Bounded immutable payload ledger for open statistics windows                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `outcome_ports`                                                                                                                                                               | Domain-owned protocols and result types for statistics, server generation and storage                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `outcome_recorder_types`                                                                                                                                                      | Immutable recorder events, outputs and typestate values                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `outcome_recorder_correlation`                                                                                                                                                | `TimingEvidence` and `timing_evidence`, the correlation group one launch's row carries                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `outcome_recorder_outputs`                                                                                                                                                    | Pure construction of outcome events, records and window summaries from one launch                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_recorder_effects`                                                                                                                                                    | Joining reducer and port effects, closing a terminal ticket, and the two typestate projections                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `outcome_recorder`                                                                                                                                                            | Pure quiet-point reading sequencer and attribution state transitions                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_recorder_reading`                                                                                                                                                    | Validates terminal readings, updates baselines and schedules bounded retries                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `outcome_recorder_driver`                                                                                                                                                     | Executes statistics-port commands and returns effects to the supervisor                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `outcome_process_sampler`                                                                                                                                                     | Bounded control-group inspection and per-process metadata caching                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `outcome_sampling`, `outcome_recorder_sampling`                                                                                                                               | Sampling cadence, failure back-off and pure recorder sample folding                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `outcome_sightings`, `outcome_shell_keys`                                                                                                                                     | In-memory child matching, and privacy-safe supervisor key and generation-digest assembly that supplies the store salt once it arrives                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `outcome_resources`                                                                                                                                                           | Helper-reaper and store-writer ownership, with a non-blocking fault path and a bounded shutdown path                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_shell_stats`                                                                                                                                                         | Bounded, privacy-safe counters for the optional recording status section                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `outcome_shell_dependencies`                                                                                                                                                  | The optional collaborators an enabled outcome shell accepts: environment, writer, statistics, server, reaper and wall clock, each defaulting to `None`; the fields are the shell's intended test seams                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `outcome_shell_status`                                                                                                                                                        | Returns the retention document an operator reads, reporting `snapshot_unavailable` when the read fails; called by `supervisor_outcomes.OutcomeShell.retention`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `drain_loop`, `drain_metrics`                                                                                                                                                 | Paces retries and observes drain progress without exit authority. See §7 for `record_settlement`, `server_drain_settle` and the fields in `metrics_schema.py`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `drain_summary`                                                                                                                                                               | Decides when a repeated drain success still deserves its own record                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| Module                                                                                                                                                                        | Responsibility                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| ---                                                                                                                                                                           | ---                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |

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
- `token_arrived(token, cache_permitted=permission)` admits the head of the
  queue, or returns the token if nobody waits. `supervisor_polling.deliver`
  samples `ServerWatch.cache_allowed` immediately before this call and passes
  only the resulting `CachePermission` value to admission.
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
  `server_release.settled` then returns a selected group only once every
  successful live reading for `RELEASE_SETTLE_SECONDS` has selected it, so one
  reading cannot release a token
  ([ADR 012](adrs/adr-0012-attributed-server-drain-release.md), issue #104); a
  verified stopped-and-empty reading releases at once.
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
`tests/test_admission_properties.py` drives the core with a Hypothesis
`RuleBasedStateMachine` against a model pool and a model server, checking token
conservation, that waiting requests hold nothing, that tokens return only after
emptiness, that server work never exceeds cached tokens, and that nothing
launches while unhealthy. `tests/test_admission.py` checks that `admission`,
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
`SERVER_DRAIN`, checks the selected pool identity, and refreshes the cache's
reachability.

`Supervisor` delegates construction of the cache watch and recovery machine to
`supervisor_wiring.watch_and_recovery`. The two answer each other: recovery
reads the watch's live holdings, while the watch asks recovery whether
automatic recovery is already pending. The watch is built first, its pending
probe is a late-resolved closure over the recovery machine installed in the
same call. The event loop samples the watch immediately before each grant.
Admission sees only the resulting `CachePermission`: permitted, denied or
unobserved. See [ADR 021](adrs/adr-0021-token-pools.md) for the application
port and ownership rules. The coupling model still checks permission at grant
time. Priority selection, token conservation and detached accounting keep their
existing transitions.

For shared-device qualification, set `BUILD_LIMITS_DEDICATED_GUILD` to an
isolated one-slot Guildmaster character device before `make test-systemd-user`.
The opt-in test verifies that a second supervisor waits until the first loses
its handle. Never use a production pool for this test.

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
drain timeout and adapter patience. Both shutdown commands call
`supervisor_shutdown._begin_stop` to record the first stop time. It then asks
`stop_report_wiring.begin` to bind the outputs and call
`stop_report_wiring.start` for the initial queue notification. Its callback
counts ordinary notification exceptions by class, so a failed notification does
not prevent later attempts. Each class produces a `notify` failure count. An
ordinary exception while writing the initial graceful-stop line is recorded as
`publish`. The supervisor delegates each tick to `stop_report_wiring.tick`.
After accounting succeeds or raises an ordinary exception, the supervisor
attempts stop progress while the watch has started and `exit_status` is unset.
If accounting failed, the drain loop receives that same exception even if the
progress attempt also fails. The narrow port supplies the state check and the
supplied sinks contain ordinary publication faults. Process-level interrupts
propagate.

`stop_report_wiring.report_port`, bound as `Supervisor._report_port`, composes a
`ReportPort` for one event-loop turn. Use this port only for staged broadcasts
and stop reporting. It supplies the watch, clock, admission counts reader,
queue and notification callable. Bind it inside the protected reporting attempt
after accounting, so a report sees the current queue. Shutdown control starts
the watch before binding any reporting outputs, so a transient setup fault
cannot lose or restart the stop deadline. Initiation uses
`stop_report_wiring.begin` to protect both bindings and initial publication
before continuing the requested admission transition, even if reporting fails.
`stop_report_wiring.sinks` supplies one shared sink binding for stop start-up
and each tick. The port cannot release tokens or terminate groups. The separate
`ReportSinks` supply journal and metric writers. `OutputBinding` defers sink
construction until the protected attempt and supplies the journal fallback when
construction fails. It belongs only to stop wiring. The metric writer is
supplied explicitly. Publication reads one counts snapshot for both the line
and progress metric gauges. An unexpected ordinary fault dispatching a report
produces a bounded `publish` diagnostic. Queue position updates use a separate
read-only stage callable in `effect_dispatch`. They neither claim a report nor
construct its sinks.

`supervisor_stop_report.report_due(port, sinks)` claims the schedule and
dispatches the due stage to two adapters. `stop_report_policy.waiting_line`
formats the line. For each reportable stage,
`stop_report_publication.priority_for` looks up the `stop_progress` rule in
`journal_priority` so the line and metric use the same priority.
`supervisor_stop_report.render_and_publish` calls that formatter and passes the
rendered line to the publication adapter, which attempts both sinks and records
bounded failures. Then `supervisor_stop_report.notify_stage` broadcasts the
stage and counts delivery failures by exception class. The existing exception
capture lives in the neutral `failure_boundary` module for report, publication
and transport adapters. This module owns only bounded exception-class capture
and has no reporting policy. `failure_boundary.FailureBoundary` catches
ordinary exceptions from each sink independently. An explicit `False` metric
result becomes a `MetricRejectedError` diagnostic. Each report failure is
recorded without replacing the original accounting error. Status reads the
stage without claiming the report and shows `none` outside a stop. No report
terminates a group or sets an exit status.

`stop_report_transport.notify_waiters` sends `Queued(position, stage)` to each
queued adapter. It returns each ordinary exception class after all reachable
waiters have had a turn. The stop-report unit records those classes through its
explicit sinks. The domain formatter `stop_report_policy.waiting_line` includes
the status command hint in its wording. `Requests.notify` uses `timeout=0.0`
for these replies so a stalled adapter cannot delay reporting or other queue
progress. `Heartbeat.queued(position, stage)` refreshes the position and names
the stop in heartbeat lines. The adapter passes the reason explicitly to
`Heartbeat.tick(waiting_for=...)`. An ordinary frame clears the previous stop
reason ([ADR 018](adrs/adr-0018-bounded-supervisor-stop-reporting.md)).

Failed-reply cleanup uses
`supervisor_requests.cancel_and_retire_failed(requests, state)` to cancel a
cohort and return admission effects for the supervisor to apply. The batch
closes ungrouped requesters and acknowledges the captured failures before
returning effects, so the caller cannot publish queue updates before
retirement. It delegates admission changes to `Admission.cancel_many`, which
owns queue and priority-ledger removal through `Admission.remove_requests` and
marks group cancellation. The pure
`admission_cancellation.cancellation_effects` selects termination and queue
notification effects without mutating state. Keep ordinary disconnects on the
scalar cancellation API; batch failed replies before processing another
compiler-pool event so surviving positions are published once.

Stop commands receive the journal writer at the supervisor boundary. The
publication adapter owns initial announcement failures. The report unit claims
and dispatches stages while requester transport builds queue replies through
`replies.queued_reply`. The decoder rejects unknown stages and normalizes
omitted legacy values to `none`, matching status and metric observations.
Normal queue frames continue to omit the optional field. `supervisor_telemetry`
holds the new observation bundle for `supervisor`.

The dedicated `stop_report_transport` unit owns stage-bearing queue delivery.
It returns failure classes and has no connection-cleanup responsibility.
`supervisor_stop_report.can_report` owns eligibility after stop start and
before exit. Wiring binds collaborators and delegates that decision. The
shutdown command records intent and starts the watch before the wiring
constructs the sinks. A later successful tick therefore uses the original
deadline even if the first notification failed.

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
where it can be, so that the kernel's OOM killer is more likely to pick a
compile than the supervisor or the cache server, which run at the user
manager's floor of 100. The score is inherited by everything the compiler
forks. The write is never fatal: a failure returns `False`, is journalled once
per supervisor process, and is passed to the ranker's `failure_observer` every
time, with two arguments: the bounded reason (`failure_reason`) and the running
count of refusals. `OomRanker` takes its `log` writer as an argument, and
`warning_ranker()` builds a ranker whose writer logs at warning, so no writer
is bound at import. The supervisor wires the ranker's `failure_observer` to the
`oom_rank_failure` metric, which carries them as `oom_rank_reason` and
`oom_rank_refusals`. In sccache mode, a generated compiler shim attempts the
same ranking for cache-miss compiles, which are children of the sccache server
rather than the admitted launch child. Cache hits do not run the real compiler
through this path. If compiler resolution or shim installation fails, sccache
remains enabled and a miss inherits the server's score. If the shim cannot
write the requested score, the miss also continues at its inherited score. The
supervisor records a bounded refusal reason in one warning per supervisor and
increments `oom_rank_failure` for each observed refusal. Setup failures have
their own once-per-reason warnings. The metric uses warning priority for the
first and each hundredth refusal; other observed refusals use info priority.
The shim's report is read in bounded pieces up to its file-size cap, with a
one-refusal reserve signal after saturation. Format 9 uses ASCII `invalid` or
`other` records terminated by a newline, without process IDs, paths or compiler
stderr. Each poll reads up to 512 bytes, retains a partial record and continues
to the 1 KiB lifetime cap. The one-byte reserve is truncated to signal one
append failure. Losing both channels, or exhausting the report and reserve, can
hide later refusals. See
[ADR 016](adrs/adr-0016-oom-rank-for-admitted-compiles.md) and
[ADR 014](adrs/adr-0014-per-request-cache-outcome-labels.md). The `/proc` the
score is written through is the ranker's `proc_root` field, so a test injects a
stand-in directory instead of patching module state. A placement test that
reports a made-up pid must use one above the kernel's largest `pid_max`
(2**22), so the real `/proc` can never hold it.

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
`SERVER_DRAIN`. The command calls
`drain_decision(read, groups, *, since, clock)` with
`DrainState.settling_since` as `since`. The decision calls `read` once, then
samples `clock`; the returned `DrainDecision.observed_at` is that monotonic
instant, so probe latency cannot backdate the settle interval. The
`server_release.SettleStarts` alias maps group IDs to monotonic start times.
The decision asks `server_release.releasable` which groups the reading covers
and `server_release.settled` which of those have been covered for the settle
period, writing nothing. The resulting `server_release.Settlement` carries
`releases` and `since`, passed on as `DrainDecision.releases` and
`DrainDecision.settling`. The command applies exactly that selection through
`Admission.release_drained`, `DrainMetrics`, the journal and
`ServerWatch.drain`, the explicit `DrainState` that carries the retention,
retry, guidance and `settling_since` fields. A failed reading clears
`settling_since`, and a reading whose only held tokens are settling leaves a
live-work classification as it was, so it neither installs a zero-root proof
nor breaks the live-work run the starvation trigger measures. A query fault is
cleared, because the reading answered the query. The command takes one
`DrainState` and one `DrainCommandPorts` bundle, which
`ServerWatch.release_drained_tokens` assembles. Each bundle field is a narrow
protocol from `buildlimits.drain_ports`: the cache probe, the admission ledger,
the metrics and journal ports, the clock, the retained age, the probe observer
and the pending-recovery callable. `ServerWatch` holds no forwarding bound
method, property alias or `ClassVar` binding for the policy. The status
predicates live in `buildlimits.drain_status` and take a `DrainState` plus the
pending-recovery callable; the status document and the recovery wiring call
them explicitly. A reading that leaves tokens held because visible work exceeds
what the owners cover records the live-work fault with its root count for the
trigger. A reading that holds tokens only while their surplus settles records
no new live-work fault. A failed reading records its own kind and backs off.
Any of these ends the settle period of a group it does not select, even when
preparing or reporting the result raises. A release journals the observed roots
and owners, and emits `server_drain_released`.
`drain_guidance.retention_message` and `drain_guidance.release_line` build that
wording; both distinguish a verified stopped-and-empty proof from a live
reading with visible compiler roots, and neither performs I/O.

`settlement_transitions.prepare_settlement(previous, *, now, selection, reason)`
classifies reporting transitions without adapter types or I/O.
`server_release` owns capacity selection and maturity. The focused reporting
module compares those domain outputs with prior intervals and assigns
operation/reason vocabulary. `drain_guidance` prepares journal wording.
`settlement_reporting.record_settlement` delivers the prepared transitions and
lines. This keeps classification separate from release policy and sink delivery.

`drain_transaction.prepare` validates identities and captures the counts,
settlement report and every journal line without changing command state or
ownership. Its frozen, slotted `PreparedRelease` record separates that snapshot
from subsequent commands. `commit` resets retained age before the synchronous
ledger release. `assign_state` then applies the captured bookkeeping and
`report` delivers only prepared observations through `DrainReportPorts`.
Fallible preparation precedes ownership changes, and reporting follows
commitment so a formatter defect or sink failure cannot lose a pending return.

`drain_metrics.record_load_state` reads the previous readability value and
emits a transition without assigning state. The command explicitly owns
readability assignment after a failed observation or committed decision.
Settlement and readability delivery return a boolean indicating acceptance. The
command intentionally discards those results. Rejected emissions are
observations and never retried as control work. When the last server-drain
group disappears, the command reports the interrupted interval before
explicitly clearing its starts. Clearing query-fault guidance never silently
clears settlement state.

`drain_guidance.settlement_lines` prepares transition wording beside the other
drain messages. The reporting module maps the prepared values to metrics and
journal delivery. The failed-probe and no-waiting paths use
`drain_transaction.report_interruption` to prepare the explicitly named
interruption cause.

`DrainReportPorts` contains only metrics, journal and cache-name values.
Reporting helpers receive this value through `DrainCommandPorts.reporting`;
they cannot probe, access the ledger or perform control operations.
`settlement_reporting` accepts prepared transitions and lines without
reconstructing a decision. `drain_metrics` retains operation, readability and
committed-release metrics. Both reporting modules share
`diagnostic_delivery.deliver` for independent sink failures. Delivery tests
construct narrow sink values without admission setup.

Settlement starts deliberately share `DrainState` with fault and retry fields.
One failed read interrupts the interval and records its fault/backoff together,
and one successful transaction assigns captured values after commitment. A
single per-watch owner prevents independent reset lifecycles. Classification
helpers receive only interval data. Clearing a fault never clears an interval.
The last-drain path reports `unselected`; an actual failed probe reports
`failed`.

The decision's ledger snapshot precedes the probe. Preparation validates each
selected object's current identity and drain state before commitment, so the
older snapshot cannot release a replacement. `server_release.release_proof`
owns the bounded proof vocabulary. `settled_from_proof` applies normal maturity
for live readings and bypasses delay only for the named verified-empty proof.

The required `DrainCommandPorts.settlement_clock` supplies both the instant
sampled after a probe and the end time of an interrupted interval. Retry gates
and backoff deadlines use `clock`. ServerWatch supplies its normal clock when
no separate settlement clock is configured. `ServerWatch.drain_command_ports`
is the single composition helper for production and fixture collaborators. The
owner-overlap fixture freezes only the settlement port. Its probe captures the
exact root count and its observer marks that sample with the current owner
count through narrow ports, without inspecting decision internals. Service
entry, serving and cleanup continue through the ordinary paths.

For each changed transition it emits the bounded `server_drain_settle` metric
with an operation counter (`settle_started`, `settle_restarted` or
`settle_released`), `settle_seconds`, `settling` and `settle_reason`. It also
writes an INFO journal line with the operation, group count, elapsed seconds,
current settling count and reason (`selected`, `failed`, `unselected`,
`settled` or `verified_empty`). Unchanged polls emit nothing. The release
record uses the returned wait as `server_drain_released.settle_seconds`. The
metric and journal sinks suppress exceptions independently.

`DrainDecision.release_reason` reports `verified_empty` for a verified
stopped-and-empty service and `settled` for a live surplus that has waited long
enough. The `settling` field holds the groups still waiting.
`DrainDecision.remaining` means visible work exceeds owner coverage. The
owner-poll regression uses `tests/fixtures/observe_owner_poll.py` to freeze
settlement time before the first drain command runs. It observes a second
client waiting on its jobserver while retry time continues to advance.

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

### 7.2. Ranking report boundaries

The compiler report channel owns file preparation and bounded reads. It returns
surviving evidence alongside a typed failure when either channel is unreadable.
The parser retains incomplete records without I/O. The reporter receives its
counter and warning sink explicitly. Launch preparation adds the
supervisor-owned ranking environment only after a compiler shim exists.
`ShimComposer` owns recording markers, while `RankingComposer` depends only on
shared compiler installation and fallback accounting. `RankedLaunch` owns no
marker and is independent of the unwrapped request type.

The supervisor polls labels periodically, independently of group removal.
`supervisor_label_polling.poll_labels` delivers faults without interrupting
admission. It preserves surviving evidence after cancellation. Before final
shutdown gauges and `supervisor_stopped`, `drain_labels` performs at most two
512-byte reads, respecting the existing 1 KiB lifetime limit. This consumes
already-readable final records without waiting for later writers or admitting
work. The once-only reserve notification remains shared with periodic polling.

`RankReportChannel.take_new()` consumes bytes within the per-poll and lifetime
budgets and consumes the reserve notification at most once.
`Ranking.take_report` combines those bytes with its pending parser state and
returns a frozen batch. It changes neither the refusal counter nor the journal.
`report_refusals()` is the explicit command that consumes and delivers a batch.
A typed read fault is passed to the source's `report_failure` command at the
supervisor boundary.

`RefusalReporter` owns the preparation, refusal, fallback and read-warning
budgets. Counting and delivery remain coupled here so every observation is
counted before its diagnostic is considered, under one shared warning owner.
The report channel and parser have no dependency on this effect adapter. Its
sink and observation emitter are injected. The application projects
`LabelSetup` from its runtime directory, score, process identity, ranker,
metric emitter and warning sink. `supervisor_composition.label_setup` binds the
production warning-priority journal sink. Setup functions receive that
projection instead of the entire supervisor. `Ranking` receives its sole
warning owner as an injected `RefusalReporter`. `RankingOnly` and
`RequestLabels` share that owner through `Ranking`, without sink overrides or
post-construction mutation. Only `RefusalReporter` receives its warning sink,
once at construction. `start_labels` reads the startup warning sink only from
`LabelSetup`, including its ranking-only replacement.

`LabelMetrics` accepts the existing `MetricsPort` and an admission-count query.
It attaches fresh gauges at each label-event emission, preserving the previous
event shape without accessing the supervisor's private metric method. Its reuse
stays scoped to label diagnostics. It neither caches counts nor publishes
periodic gauges. The repository has no equivalent generic gauge-event adapter.

`LabelSource.prepare_and_compose` explicitly prepares ranking-report files,
installs the compiler shim and reserves a marker when recording. It also
delivers any ranking fallback observation. The lower-level
`ShimComposer.compose_and_reserve` keeps its existing API. Marker-only
composition writes no ranking report. `RankedLaunch` is the sole ranking-only
result. `Unlabelled` has the original argv, environment and optional fallback
reason, with no shim field. `RankingOnly` binds the null object's marker
commands alongside its source commands, without inheriting `NoLabels`.

`LabelPolicy` groups only the optional `Ranking` and injected `FallbackCounter`
for a recording source. The repository has no existing equivalent value object.
Keep its reuse scoped to label composition, preserving the caller's counter
identity. It owns no files or effects and does not replace `LabelSetup`'s
application projection. A composer carries its closed fallback reason in
`Unlabelled.reason`, so diagnostic delivery uses the decision directly instead
of inferring it from a mutable tally. A launch with no fallback has no reason.

The `shim_rank_fallback` event is independent of outcome recording. Its closed
`shim_rank_reason` covers only composer, compiler-resolution and shim-install
failures, and `shim_rank_fallbacks` counts failed ranked launches. The
`rank_report_failure` event uses `rank_report_operation` (`prepare`, `primary`,
`reserve`), `rank_report_category` (`missing`, `denied`, `other`) and the
running `rank_report_failures` count. These events use info priority, and are
written only when `journal_success_records` is `each`; in `summary` mode
`SummaryTotals.note_rank` keeps the running totals for the `gauges` record. It
takes the event name, and refuses one that has no running total. The separate
once-only operator lines use warning priority. Paths, process IDs and exception
text are excluded from both event dimensions and channel lines.

`ranking_test_helpers.ranking_harness` shares only real label wiring and a
recorded metric sink over the existing recovery harness. Ranking observation
and cancellation tests keep their policy transitions and faults explicit.
`_prepared_ranking` stays local to the delivery tests. It provides real report
files, a counter and a list-backed sink without supervisor setup.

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

Ordinary queue frames omit `stop_stage`, which decodes as `none`. During a stop
the supervisor sends `draining`, `slow` or `blocked`. The value `none` denotes
normal operation and is never sent as a queue stage.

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

`status.describe` builds the status document from the supervisor's own state:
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

`status._pool_configuration` reports the pool settings at the top level of the
status document. For `pool_backend: local`, `pool_scope` is `supervisor`,
`capacity_source` is `enforced` and `device` is `null`. For
`pool_backend: guildmaster`, `pool_scope` is `shared`, `capacity_source` is
`configured` and `device` is the configured path. The device controls the
shared capacity, so the configured value cannot tell a caller how many slots
other supervisors have taken.

Keep this formatting local to the status adapter because configuration
validation and admission policy own different decisions and do not share this
presentation shape. `status_render.render` is a pure function of that document,
pinned by Syrupy snapshots.

The status and recovery document commands share `document_cli.document_parser`
for their program name and raw `--json` option. Each command adds its own
operational flags after that common setup.

Admission readiness is a separate, pure classification. `status.describe`
passes the supervisor health and closing flags, one frozen `Counts` ledger
snapshot, the immediate `drain_fault_kind`, and the recovery outlook fields
`automatic`, `phase`, `attempts` and `pending` to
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

The `devhost.buildlimits` provisioning collection and its role live in
dev-env-rocky, which owns host provisioning. That external consumer must use
`build-limits-status --ready` or `.admission.ready` for generic admission
readiness; command success or `healthy` alone is only a process and pool health
signal. Keep `healthy` for health checks, `caching` for cache reachability, and
drain and recovery fields for maintenance decisions.

`cache_recovery.CacheRecovery` is a four-phase machine — `quiescing`,
`stopping`, `accounting`, `restarting` — advancing at most one step per tick.
Its calls are bounded and its retries delayed. An automatic transaction whose
retained tokens attribution returned before the stop has lost its premise:
`CacheRecovery.premise_lapsed` detects it in `quiescing` or `stopping`, and
`recovery_abandon.retire` clears the barrier, queues a start (a no-op while the
unit still runs), releases the recovery hold and finishes the transaction, so
the cache is never stopped for work admission no longer holds. The accounting
phase verifies the strict stopped-and-empty proof itself through
`recovery_account.account`, because the drain probe can return every token by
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
work releases every token once it settles, and a settling reading installs no
fault, so a retained sccache drain normally cannot show it. The staleness proof
is a retained drain held without a break for `RECOVERY_STALE_DRAIN_SECONDS`.
The machine measures that age itself with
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
clock. A retirement that gives up because the restart keeps failing
(`recovery_abandon.retire`) retires the age too. A partial release also
restarts the age for the groups that remain: the trigger cannot identify which
token the reading returned, so a newer drain never inherits an older one's
staleness proof. The age is sound for the remaining token: attribution has
already returned everything below the cached groups' capacity, so a token still
held after the stale limit is covering work no owner can explain.
`recovery_starvation.refusal` decides whether a transaction may open at all,
and refuses only on a faulted manager transport. `blocked` decides whether the
stop must wait, and adds the cached-moving clause. Opening early is safe
because the open transaction holds new compiles off the cache.
`recovery_starvation.proof` names which proof acted (`detached` or `stale`):
the opening is journalled with its reason, which carries the retained age, and
an age-opened transaction adds one to the `recovery_stale_openings` counter of
the `cache_recovery` event.

Release diagnostics are prepared before the ledger relinquishes ownership. The
command checks each selected group against the current identity and drain
state, then formats release and retention wording. The synchronous ledger
contract removes exactly those current groups. Release gauges project that
removal from the pre-command counts. A formatter defect therefore leaves tokens
owned and retryable. Once release commits, `diagnostic_delivery.deliver`
returns a failure result for any rejected sink call, including closed streams
and custom sink errors. Only sink calls enter that boundary. Formatting, gauge
preparation and policy errors propagate before commitment. Settlement
transitions are also prepared without effects. A failed preparation retains the
original mature interval and emits no completion event. After ownership release
commits, only validated released identities contribute to the completed
settlement count. This helper is specific to failure-isolated drain diagnostics
and does not wrap admission commands.

A long hold that opens no transaction, under the manual policy or with no
request waiting, would leave nothing at warning.
`recovery_guidance.warn_if_stale` covers it. `CacheRecovery` calls it on each
idle tick, before it asks `starvation`, and it writes one warning for each
unbroken run held for `RECOVERY_STALE_DRAIN_SECONDS` or longer.
`RetainedDrainAge.is_announced` records that the run has been announced, and
the function clears it when it next reads an age below the limit. It stays
silent when `starvation` would open a transaction, because the opening writes
its own warning, and in a mode that owns no managed server, which has no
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
`CacheRecovery.describe` adds `automatic`, `opens_in` and `pending` from
`recovery_outlook.outlook`, and `status_render` prints the idle line from
`opens_in`, honouring an explicit `null`, and falls back to `cooling_for` only
for a document without the key. `status.describe` calls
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
queues the stop. `CacheRecovery.request_stop` delegates to it and `_try_stop`
calls that method. The `DrainLoop` internal-error action involves no cache
recovery and stays mandatory. Deferred: shortening
`RECOVERY_STALE_DRAIN_SECONDS` when retention covers most of the pool.

The automatic stop has a second, longer deadline. `_try_stop` first applies
`blocked`, then asks `recovery_roots.stop_verdict` whether the roots evidence
suffices. The pure `roots_verdict` answers `exempt` for a manual transaction,
`proven` when the probe saw zero roots, `deadline` once
`RECOVERY_ROOTS_GRACE_SECONDS` (600 s, twice the stale limit, defined in
`recovery_starvation`) have passed, and otherwise `waiting`, which fails the
attempt and backs off as before. The clock is
`recovery_roots.VisibleRootsGrace`. It starts at the first stop attempt of an
automatic transaction that finds nothing cached moving and a root visible, and
it is reset when `blocked` refuses the stop (a cached group moves again, or the
manager faults), when the roots clear or cannot be counted, when a transaction
opens and when it ends, so no later transaction inherits a start, which is the
sibling of the retained-age bug fixed by retiring the drain age at accounting.
Only a probe that established a positive count
(`drain_status.roots_are_visible(state)`) accrues grace: an unknown count is
neither the zero proof nor a visible root, so it answers `waiting` and breaks
the run. The deadline never weakens `blocked`: `cached_moving == 0` is still
required. A stop taken on the deadline is journalled with the elapsed time and
adds one to the `recovery_roots_deadline_stops` counter once the stop is
accepted; the transaction document reports the running clock as `roots_waited`
and `build-limits-status` renders it. The logic lives in `recovery_roots`
rather than `recovery_starvation` only to keep both modules inside the size
ceiling. `recover_cli` polls under `--wait` and reports "unknown", never
"complete", when a query fails part-way.

The supervisor and adapters emit bounded, identifier-free native journal fields
through `metrics.Metrics` over a `JournalSink`; emission failures are isolated
from admission and build results. `SupervisorTelemetry` groups the supervisor's
optional metrics and span ports without coupling their output contracts.
`metrics_query` owns the capped `journalctl` query, `metrics_records` validates
records and source trust (`present_samples` and `of_event` select report
inputs), and `metrics_report`, `metrics_pressure_report` and
`metrics_priority_report` aggregate their respective report sections.
High-water values are producer-lifetime maxima; drain counters are cumulative
snapshots and are never summed. The metrics schema accepts `none`, `draining`,
`slow` and `blocked` for `stop_stage`. Long-stop reports emit `stop_progress`
only at `slow` or `blocked`, with elapsed `stop_seconds`.
`journal_priority.RULES` assigns `warning` to `slow` and `err` to `blocked`.
Exceptions that escape a report step emit `stop_progress_failed` with the closed
`stop_progress_reason` tokens `claim`, `render`, `publish` or `notify`, and a
capped `stop_progress_failure_count`. The warning journal line contains only
the operation and exception class; it omits exception text and identifiers. The
individual journal and metric sinks keep their own best-effort handling for
`OSError`.

Ordinary queued-reply send failures are still added to
`Requests.failed_replies` for normal cancellation cleanup. At stop start and on
each periodic report, the supervisor uses the same notification path. It
attempts every queued adapter even when an earlier send raises an ordinary
exception. After the last attempt it reports the unexpected failures under
`notify`, grouped by exception class.

Per-request records carry only request-specific fields. `request_admitted`
holds the cache path, backend and `priority_class`; `request_finished` holds
the outcome, reason, cancellation, cache path, wait, runtime and
`priority_class`. The class is one of the closed tokens `gating` and
`ordinary`, and is recorded whether or not `admission_priority` is enabled. The
`priority_sections` function adds a `priority` section for classified finished
requests, with per-class finished counts and wait percentiles. A legacy window
without any class retains the earlier report shape. Neither record repeats a
supervisor-wide count. `metrics_gauges.GaugeAccumulator` owns that snapshot
instead. `observe` folds one sample into the interval peaks and a producer-side
integral of queue depth, `is_due` answers whether a record is called for,
`record` shapes it, and `settle(..., accepted=...)` closes the interval or
defers the next attempt. A record is due when the interval has elapsed, when a
stepped count moved by at least `GAUGE_STEP` and `GAUGE_MIN_SPACING_SECONDS`
has passed, or when shutdown forces one. `is_due` and `record` are queries; only
`observe` and `settle` change state. Retry deferral stays in the accumulator
because it is the same spacing policy that defers a step-triggered record, and
`settle` is the one place that learns whether the interval was delivered.
`metrics_schema.SUPERVISOR_WIDE_FIELDS` names the split so producers and tests
can assert it. A failed emission keeps its peaks and integral and defers the
next attempt by the minimum spacing, so a lost record costs one interval rather
than the measurements in it.

Two units sit at that boundary, both in `metrics_pressure`. `EventForwarder` is
a port adapter: `emit` forwards the event it is given and holds no snapshot or
interval state, so no event is a publication point. `GaugePublisher` owns the
accumulator and the cached snapshot reader: `sample(now)` folds a reading, and
`publish(now, force=...)` returns a `Publication` saying whether the record was
written, not due, unread at its endpoint, or refused by the transport. It
contains a raising `emit` and reports that as a refusal, so `SUPPRESSED` is
never its result: that outcome belongs to the `supervisor_observability`
boundary described next, which returns it when any other exception escapes a
publication attempt.

`supervisor_observability.configure` builds the publisher over the supervisor's
port before wrapping that port in the forwarder, and returns
`ObservationPorts(pressure, gauges)`. The tick and the admission boundary call
`sample(supervisor, now)` before `publish_due(supervisor, now)`. When the
sampler raises, `sample` returns false and `before_effects` returns
`Publication.SUPPRESSED` immediately. This keeps a later publication result
from masking the fault. The supervisor still runs the committed effects.
Shutdown calls `publish_final(supervisor)`, which samples at that instant and
forces the last record. Publication failures stay inside the observation
boundary so a telemetry fault cannot count as a control fault in the drain loop
or change the process exit status. Shutdown logs the outcome and writes the
forced record before `supervisor_stopped`, so a reader that sums intervals sees
the last one.

`Supervisor._apply` folds a sample before it runs any effect handler. Admission
has already applied the transition an effect describes, and a `Launch` handler
blocks in the systemd scope call, so a later fold would integrate the old queue
depth for the length of that call. A new effect handler that can block on
external work therefore inherits the correct ordering rather than needing to
sample for itself. `tests/test_supervisor_gauge_timing.py` pins the behaviour
with a placement that advances a fixed clock.

`tests/test_metrics_gauge_replay.py` pins the maxima contract. It renders
recorded workloads through both producers and compares what the report
publishes, including one run whose queue and held peaks fall between two
snapshots, so a fold that keeps only boundary samples fails the comparison.

Gauge readers must be deployed before gauge writers. `metrics_query` accepts
`gauges` and the fields it carries in this release, while an older reader
treats the event as unknown and drops it.
[Migrating to gauge snapshots](migrating-to-gauge-snapshots.md) gives the order
and the volume figures; [ADR 009](adrs/adr-0009-supervisor-gauge-snapshots.md)
records the decision.

The outcome event schema is registered before the supervisor integration is
enabled. `cache_outcome` carries one bounded classification per cached launch;
`outcome_reading` and `outcome_store` carry aggregate failure and operation
counts, and `archive_run` carries one closed status, reason, action and
eviction-cause counts, retained totals, failed sequences and runtime for a
timer firing of the archive command. `metrics_report` leaves `cache_outcomes`
empty until one of these event types is present, and computes attributed
coverage from `outcome_attribution` over cached `request_admitted` records
rather than trusting a separate count field. `tracing_export` reserves
`statistics_read` and the three store operations with the fixed
`statistics_query`, `store_io` and `salt` failure categories.

The outcome store is version 5. Versions 1 to 4 remain readable.
`OutcomeRecord` carries `admitted_at`, `outcome_reason` and
`outcome_attribution` beside the version 1 fields, plus
`label_time_provenance`, which the current recorder writes as `verified` for
every row it dates at the statistics reading. Version 4 adds
`generation_digest`, the salted server generation the reading observed, and
version 5 adds the correlation group: `completed_at`, `attempt` and
`supervisor_generation`. A version 1 row decodes the version 2 fields as
`None`; a version 1 or 2 row decodes the provenance marker as `None`, which
means unproven, never false; a version 1 to 4 row decodes the correlation group
as `None`, which means uncorrelated rather than a fabricated identity. A
present but malformed admission time, marker, digest or token is corruption
rather than absence. The accepted row shape is fixed by the document version,
so a current row that omits a field is corrupt, and the encoder refuses to
write a row carrying evidence into a document whose version cannot state it:
the older shape has nowhere to put it. That refusal reaches the recorder as a
discarded append: `StoreWriter.append` catches it with the other encode
failures and publishes `StoreResult("append", "save_failed", discarded=1)`,
which the shell folds into `store_discarded` and the `outcome_store` metric
carries with `store_reason="save_failed"`, so a version refusal is visible in
status and telemetry without a token or a path in either. The other two new
refusal boundaries already report themselves. `build_shell` catches any
construction failure — the only way a generation mint can fail — logs
`cache outcome recorder disabled during initialization` and emits
`outcome_reading` with `outcome_reason="recorder_disabled"`. An admission-clock
read happens inside the `scope_placement` span, whose `finish` states a fixed
`failure_category` and which the placement handler already uses to fail the
launch; a separate log line there would duplicate the span record and sit on
the launch path.

The live correlation counts reach telemetry through `outcome_offers`, whose
only fields are `offered_uncorrelated_rows` and `offered_repeated_attempts`;
the event is emitted only when one of them is non-zero, so a healthy recorder
publishes nothing. They are process-local by construction: the shell sees only
the rows it offered, so the replay's `duplicates`, `conflicts` and
`uncorrelated` counts over the whole store remain the authoritative ones. A
contradictory pair is therefore classified offline, not at the live boundary,
and `snapshot_store` refuses a history with a `ClockOrderError` message that
names the file; the dataset command prints it and exits non-zero.

`outcome_key.generation_digest` is the one place the digest triple is joined,
and `outcome_shell_keys.generation_digest` the one place the shell supplies the
salt, so a recorder without a salt states no generation rather than an unkeyed
one.

`supervisor_placement.mark_admission` sets both `entry.admitted` and
`entry.admitted_at` at launch, before the stray-process guard refresh and
before placement runs. `Groups.place` fills each value only when it is `None`,
so a marked decision is never re-stamped by a later clock read; a direct caller
that marked nothing is still filled in before the fork. `Launched` carries the
value, and the recorder copies it onto every row emitted for that launch.
`observed_at` is the time the label or refusal became known, and the recorder
takes it from the event that caused the emission: the poll result whose query
returned, the gate that opened, or the stop that closed recording. A group's
completion time is carried on `Ended` and on the retained launch as evidence,
and is never a row's label time, because sccache exposes no label until the
statistics query that reads it returns. Every row one reading emits, its window
summary included, shares that reading's moment, so two launches finishing out
of order cannot produce a store whose recorded clock runs backwards.
`_row_time` falls back to the launch's completion only for a purely synthetic
event that carries no wall clock at all. `observed_at` is never reduced by
`runtime_seconds` to manufacture an admission time. The dataset adapter maps
the value onto `Event.admitted_at`, and `Snapshot.stats()` counts the labelled,
decision-timed, availability-timed and scored populations separately. The
correlation pair `(supervisor_generation, attempt)` is what tells one
invocation from another, and `predict.timing.audit` classifies each event
against the decision, availability and correlation gates with a closed
exclusion vocabulary. `predict.history` exposes four functions the replay
composes, and each takes an optional `usable` or `excluded` flag sequence so a
caller that has already run the audit does not run it again.
`label_batches(events, excluded=...)` skips only the rows the caller marks
excluded; it runs no audit of its own, so a caller such as `predict.phases`
must compute the correlation exclusions and pass them. The other three derive
the flags when they are omitted: `prediction_moments(events, usable=...)`,
`features(events, ..., usable=...)` and `released_labels(events, usable=...)`
run `predict.timing.audit` themselves, so their default and an explicit audit
agree by construction. `predict.scoring`'s
`heldout_positions(walk, name, probabilities, independent=...)` takes the same
idea to the comparison: when `independent` is supplied, held-out rows whose
position it does not mark are excluded from the paired difference while the
stream-position span is kept, so a block still covers the same moments.

`predict.snapshot_clock` owns the two chronology rules a history must satisfy
before it may be scored. It is a domain module, so `ClockOrderError` carries
the moments it compared and no rendered text or path; `snapshot_store` catches
it and builds the operator-facing sentence there, which is where the file being
read is known.

`StoreHeader` carries the `version` its document was read at or will be written
with, defaulting to `FORMAT_VERSION`, and decoding preserves the file's own
value. `encode_line` takes the document version a row is written into, because
the accepted row shape differs by version: a row is encoded in the shape its
header can hold, and a verified row cannot be written into a document that
cannot state its provenance. Every reader that decodes rows beneath a header
passes that header's version on - `decode_lines` for a whole document and
`DocumentReader` for a streamed segment - so an older document's rows stay
readable while a current row that omits its marker is refused. A restart that
loads a header older than the current format settles the file before the writer
becomes ready: a segmented store seals the old active file through
`outcome_store_sealing.seal`, and a compaction or seal always installs a
current header. A failed seal clears readiness rather than appending above the
old header, so no current-format row is ever written beneath a header that says
the file cannot hold one.

`buildlimits.predict.accounting` folds decoded rows into the bounded
`StoreAccounting` value stored once in the snapshot's `diagnostics` block.
`observer_accounting.ObserverAccounting` folds the recorder's journal events
into the matching observer denominators; `journal_provenance` re-exports it
beside the provenance value it is attached to. Its `by_store_reason` map adds
the discarded rows by their closed `StoreReason`, so retention loss (`expired`)
is told apart from a failed write (`save_failed`, `seal_failed`, `corrupt`,
`version_mismatch`); only a result that actually dropped a row contributes, so
the map sums to `store_discarded` and a clean append adds nothing to it. The
snapshot loader reconciles the stored counts before a report can print them, so
a corrupted or hand-edited block is refused, and the journal codec requires the
store-reason map to sum to the discarded total.

Issue #68 also asks for label loss by sccache generation, and a version 4 row
answers it with a correlation key rather than a process identity. The
generation is `(invocation, pid, starttime)`; persisting that would put a host
detail in a privacy-safe store, so `outcome_key.generation_digest` HMACs the
triple under the store's own salt, joining the parts with a byte neither an
invocation nor an integer can contain. Only an **attributing** reading writes a
digest: the reducer withholds it from every other emission, so a baseline, a
refusal, a `generation_changed` window and an overflow all write null, because
none of them proves which single server produced their rows. `StoreAccounting`
therefore holds two maps on the same buckets, `by_generation` for rows and
`labels_by_generation` for the labelled rows within them, with `unrecorded` for
rows that name no generation. The pair is what separates a busy generation from
a productive one; a row total alone cannot. The loader requires the labelled
map to name only buckets the row map holds, never to exceed its own bucket's
total, and to sum to `labels` rather than to the row count, because the two
maps partition different totals. A version 1 to 3 snapshot has neither map and
loads with every row and every label under `unrecorded`, which is what its
history states.

Two more observer rules keep its denominators honest. `store_records` counts
only `operation == "append"` results: a compaction reports the rows it retained
and a seal the rows it released, but neither wrote a row the store did not
already hold, so a mixed total would count some rows several times while the
report called it appends. `by_store_operation` keeps every operation visible
beside that total. And `record_omitted` counts the published outcomes that
produced no store row, because the recorder knows why it did not key a launch;
`by_omission_reason` breaks them down by the closed `RecordOmission` reason the
event carries, and the journal codec requires the map to sum to the total. An
event that carries no omission field is counted in `record_omitted_unrecorded`
instead, and the codec requires the omitted and unrecorded totals together to
fit inside `outcomes`. Two checks are all the counts support, and neither is an
identity: the omission breakdown sums to `record_omitted`, and those omissions
fit inside the published outcomes. The report therefore names the categories a
published outcome can fall into — appended outcome row, pre-store omission,
discarded write, outstanding queued write — and states that it does not prove
that identity, because `store_records` also counts a reading's window summary,
`store_discarded` also counts evictions, and an outstanding queued write is not
measured at all.

`record_omitted` is a token on the `cache_outcome` event, not a counter. The
schema's `RECORD_OMISSIONS` vocabulary fixes its values, and one event
describes one outcome, so an omission count is derived from the events rather
than published as a field of its own. Classifying it as a counter made
`Metrics.emit` drop the field from every event, which silently removed the one
piece of evidence that names why an outcome produced no row.

The quiet-point gate in `outcome_gate` no longer requires an empty queue; every
reading, baseline included, still requires no cached movement or detached
drain, because a compilation in flight at the boundary would move counters into
the next window. A window overflow resets the baseline in `outcome_recorder`.

Request-labelled launches (ADR 014) bypass the window. `Groups.labels` is a
`LabelSource`: `NO_LABELS` unless sccache needs ranking or recording.
`RequestLabels` uses `Ranking` to send `BUILD_LIMITS_OOM_SCORE_ADJ` and
`BUILD_LIMITS_OOM_REPORT` only to a wrapped compiler. The shim raises the score
only on a real compile (ADR 016). The supervisor prepares an empty report and
checks for a non-empty refusal independently of channel warnings. Compiler
output must remain cacheable. A ranking-only launch reserves no marker. The
shared private server in `tests/test_request_label_sccache_host.py` supports
both label checks and `tests/test_miss_rank_sccache_host.py`.

`build_shell` returns an `OutcomeWiring` of the shell and its label source, and
`Supervisor` unpacks it into `outcomes` and `groups.labels` in one assignment;
`build_shell` assigns nothing itself, and a failed recorder keeps any
configured ranking. The returned source is not started. `Supervisor.start` calls
`supervisor_outcomes.start_labels` next, by name, because `LabelSource.start`
creates the marker directory and deletes every marker an earlier supervisor
process left in it. A source that cannot start is replaced by a source without
markers. Ranking continues and requests keep the counter window.

`RequestLabels` holds one unit of each kind and offers the groups only the
`LabelSource` methods they call: `fallbacks`, `prepare_and_compose`, `take` and
`discard`, plus `start` for the composition root. It does not inherit from them.
`ShimComposer` (`request_composer`) separates deciding from acting:
`inspect_request` reads the file system to find the compiler, anchoring relative
`PATH` entries at the request's directory with the helper the adapter uses
(`compiler_resolution.locate_program`), and returns `WrapPlan` or
`FallbackPlan` without installing, reserving or counting anything. A file
system that cannot answer is the fallback `compiler_lookup_failed`, not a
missing compiler. `compose_and_reserve` installs the shim, reserves the marker
and counts any fallback, returning `Labelled` (which names the shim and marker)
or `Unlabelled`.
`group_compose.compose_launch(labels, backend, entry, cached=...)` takes only
the label source and the cache backend, reads the entry and changes nothing it
is given; its `LaunchCommand` carries `is_labelled`, and `Groups.place` is the
one place that records it on `Pending.is_request_labelled`. `Groups.place` then
passes the `LaunchCommand` to `Groups.launch_spec`, which only builds the
`LaunchSpec` and writes nothing. The composer sets
`BUILD_LIMITS_REQUEST_MARKER`, a name that deliberately does not start with
`CARGO_` so sccache never hashes it. `MarkerCollector` (`request_collector`)
reserves the marker for a labelled group with `clear_and_reserve`, which first
removes any stale file at that path, reads it once as `RequestEvidence` when
the group ends, and removes it. `MarkerDirectory.read` only classifies and
returns `MarkerUnreadable` when it cannot read the file; `MarkerCollector` owns
the policy that maps that to `unreported`. `remove` deletes and `take` does
both. Neither constructor touches the disk: `RequestLabels.start` creates the
marker directory and sweeps markers an earlier supervisor left, and the outcome
set-up calls it once. A launch that cannot be wrapped composes exactly as
before and is counted by reason in the shared `FallbackCounter`, read as
`RequestLabels.fallbacks`. `LaunchPayload.is_request_labelled` makes
`outcome_recorder` track the launch outside the window, the group-recovery path
collects the evidence on `Ended`, and `outcome_request_label.label_request`
maps it to a result. On the adapter side,
`compiler_resolution.resolve_compiler_may_start_proxy` (named for the proxy it
may run) returns `Resolved` or an `Unresolved` carrying a closed reason, and
`prepare_request_environment` is the step that calls it. Store format version 6
changes no row shape; it only admits the `request` attribution, and
`encode_line` refuses it beneath an older header.

`OutcomeTelemetry` maps reducer outputs to those metrics and owns the bounded
`statistics_read` span. `outcome_reading` is transition-only: it carries a
changed `outcome_reason` or `gate_reason` label, while the counters `readings`,
`readings_skipped`, `readings_failed`, `child_samples_taken`,
`child_sample_failures` and, when success records are summarized, `selections`
and `selections_quiet` accumulate and are reported by one summary per minute
and one forced summary at shutdown. Labels and counters never share an event,
so report totals are exact sums and a steady failing loop costs two events a
minute rather than one per reading. The recorder's pure transitions stay in
`outcome_recorder`; `supervisor_outcomes` owns the server identity probe,
statistics child and privacy-safe key construction, and `outcome_resources`
owns the reaper and the asynchronous store. A recorder fault on the selector
thread only requests cancellation there — one non-blocking reaper poll and
`close(0.0)` — while later ticks keep advancing the same cleanup, and only
`close()` spends D17's one-second deadline. RFC 0002's live acquisition and
H2/H3 verdicts currently describe sccache 0.14.0. A proposed extension would
put backend-specific observers behind the typed `OutcomeObservationPort` while
keeping normalization, bounded persistence and replay inputs shared. The
current implementation remains the W1 sccache recorder described above; the
proposal does not imply that kache collection or prediction is implemented.
Kache execution support itself is a separate decision, recorded as ADR 006 on
draft PR #43; neither that draft nor this proposal implies the other. See
[ADR 007](adrs/adr-0007-cache-outcome-observation-port.md) and the
[cache-hit prediction ExecPlan](execplans/cache-hit-prediction.md) for the
proposed boundaries and gated milestones.

Both `PeerServerProcess` and `ProcessSampler` read field 22 through
`proc_trees.read_process_starttime`; that shared reader owns `/proc` decoding
and validation, while each adapter keeps its own failure policy. The process
sampler reads the managed server's control group through `PeerServerProcess`;
raw argv and metadata remain in memory. Samples run every 250 ms only while
cached groups move, inspect at most 64 processes and back off after failures.
H2 and H3 replay read only the local store; neither queries journald nor feeds
a result back to admission. An optional `cache_outcomes` object is added to
status only when recording is enabled.

The restart path adds three bounded observations. The adapter's one
`adapter_finished` summary carries `restart_retries`, the attempts spent
because the supervisor refused as `restarting` or went away before admission,
and the pressure report summarizes it beside `busy_retries`. The
`health_changed` event takes the token `restarting` when a graceful stop
begins, and `supervisor_stopped` ends it, so the journal timestamps bracket the
drain without a separate duration field. A start-up stop of a live cache emits
one `cache_quiesce` event whose `quiesce_outcome` is `stopped`, `refused` or
`timed_out`, with `quiesce_seconds`; nothing is emitted when the cache was not
live. OpenTelemetry tracing adds one `scope_placement` span per supervisor
placement and an `adapter_restart_retry` span only when admission encounters a
restart. Both carry elapsed milliseconds, a bounded outcome and failure
category, the known stop mode, and a capped retry count. The adapter imports
the SDK only after its first restart. The runtime dependency
`opentelemetry-sdk>=1.45.1,<2` is declared in `pyproject.toml` and installed
with the project by `make build` (`uv sync --group dev`).
`tracing_sdk_export.JournalSpanExporter` writes fixed-vocabulary span fields
through the same non-blocking journal socket; it drops telemetry on failure and
never records request data, paths, credentials or raw errors. Generated trace
and span identifiers are fixed-width hexadecimal values. See
[ADR 003](adrs/adr-0003-bounded-restart-tracing.md) for the exporter and schema
decision. Within `tracing_sdk_export`, the module-private `_TraceSinkPort`
requires only `emit_trace(record)`, which the production `JournalSink`
implements. Keep this port scoped to span export rather than treating it as a
general journal or metrics API. Schema validation and capped failure-count
helpers stay inside the tracing transport; metric counters keep their separate
owners and limits.

Keep per-request volume out of the journal. `DrainMetrics` counts every
attempt, fault and recovery, and composes `drain_summary.SuccessSummary` to
decide which success records are worth writing. The summary records a success
that changes the operation's last state, and otherwise at most one per
operation every `drain_summary.ROUTINE_SUMMARY_SECONDS`; the summary's injected
`clock` makes that interval testable, and the counting rules stay in
`DrainMetrics`. `DrainMetrics` emits before it asks the summary to record, and
records only a record the port reports as accepted, so an emission the operator
never received is never remembered as written: the next identical success stays
a state change and is emitted again. Emission therefore answers rather than
only signalling failure. `MetricsPort.emit` and `MetricsSink.emit` return
whether the record reached its destination, and `metrics.Metrics` keeps
absorbing transport exceptions instead of raising them, so the answer is the
only channel through which a caller can learn that a record was lost.
`metrics.NullSink` reports success because nothing was configured to send, while
`JournalSink` reports `False` when the host has no journal socket at its path.
The `drain_operation` vocabulary accepts `drain_probe` for new records, naming
the live cache reading behind the drain decision, and keeps `accounted_cache`
for records in journals written before that rename.

`journal` renders line text and writes it; `journal_policy` decides which lines
are written and applies that decision. `journal.log` takes the stream it writes
to, an explicit `priority_prefix` and a `priority` (default `Priority.INFO`,
which writes no prefix); `Journal.write` and `JournalPort.write` take the same
`priority` keyword. A caller that passes a `priority` and no prefix lets
`journal_stream.line_prefix` resolve it, and that is the one place a diagnostic
line reads the process environment: `line_prefix` falls back to `os.environ` for
`JOURNAL_STREAM` only when no `environ` is passed, so a test sets the variable
with `monkeypatch.setenv` rather than patching a module. A caller that has
already resolved the prefix passes it and reads no environment. The policy has
two units with one responsibility each: `journal_policy.resolve_routine_lines`
returns a `RoutineLines` value object from an environment mapping, and
`journal_policy.RoutineLineWriter` writes lines to one stream, applying that
value. `journal_policy.journal_writer` is the composition-root entry point: it
resolves the setting once and binds it to the same stream, so the stream whose
device and inode decided the `<7>` prefix is always the stream that receives
the line. The service entry point calls it once, reading
`BUILD_LIMITS_ROUTINE_LINES` and `JOURNAL_STREAM` there, and the writer travels
with the supervisor to the requester and placement code. Pass `routine=True`
only for a line written for healthy, high-volume work, such as an admission or
a clean finish. `journal_policy.is_routine_finish` classifies a finish without
doing I/O, and the caller pairs it with `journal.finished_line`. A routine line
is written only when the variable is `1`, and then carries the `<7>` debug
priority when the stream is the one `JOURNAL_STREAM` names.
`journal_stream.journal_stream` (which `journal_policy` re-exports) reports
that comparison as a `JournalStream` rather than a `bool`, so a stream the
probe cannot inspect — replaced, in memory, or already closed — is reported as
`UNINSPECTABLE` instead of being folded into `OTHER`; `resolve_routine_lines`
resolves such a stream without a prefix, keeping the line visible rather than
printing a literal `<7>`. The variable is the switch because `LogLevelMax=` on
the user unit did not filter these lines under systemd 257. Anything an
operator may need to act on keeps the default priority and is always written.

### Fault priorities

`journal_priority.RULES` is the one table of states and priorities (ADR 015).
It is pure policy: `metric_priority(event, fields)` takes the schema's own
names, with counters already integers, and returns a `Priority`. `Metrics.emit`
takes the decision while the record is still structured:
`metric_priority.record_priority(event, fields)` parses the bounded counter
text into integers (`metric_facts`, the one place that does) and asks the
table. It hands the `Priority` to the sink as
`MetricsSink.emit(record, priority=...)`, so `JournalSink` only writes it as
the record's `PRIORITY` and reads neither the `BUILD_LIMITS_*` keys nor the
table. A diagnostic line takes its priority at its call site through
`journal.log(priority=...)`; `journal_stream.line_prefix` turns that into a
leading `<N>` only when the stream is systemd's journal stream, so a terminal
or a file never shows it.
`cache_modes.reachability_line(cache_mode, reachable=...)` words the line
`ServerWatch` writes when the cache becomes reachable or unreachable: it names
a managed server only for a detached mode, and the caller chooses the priority.
Add a rule and its row in the users' guide table together:
`tests/test_journal_metric_priority.py` fails when the table and the code
differ, and when an event is neither ruled nor declared routine. A state that
is routine on a busy host, such as a token held for a few seconds after a
cancelled build, stays at info; only a state an operator should look for is a
warning, and only one that needs them is an error.

`unit_faults.read_units(runner=systemd.run)` asks the user manager for failed
`buildlimits-*` units and pending jobs through `busctl`, never raises, and
returns an error string instead; the status command adds its lines without
changing the exit status. The `runner` is the injection point: a test passes a
function that answers each `busctl` call from scripted rows (see
`tests/unit_manager_double.py`). The two calls are read independently, so a
refusal of one keeps the rows of the other. Every row is checked against the
whole shape of its signature before it is filtered by the `buildlimits-`
prefix, so a short or mistyped row is an error rather than an absent unit. The
error is escaped to ASCII and then limited to 240 characters. `as_document`
turns a reading into the `units` object of the status document, and
`UnitReader` names the zero-argument callable that produces a reading.

`request_observation.RequestObservation` bundles the places one request reports
a terminal outcome: `metrics` is the failure-isolated emitter and `lines` is
the supervisor's `RoutineLineWriter`. Every field defaults to `None`, and
`Requests` substitutes its own defaults, so `Requests` takes one dependency
bundle instead of a growing keyword list. The supervisor-wide gauges are not
part of the bundle: they reach the journal through the periodic snapshot, and
`effect_dispatch.record_admitted` emits its own record rather than enriching
one. The supervisor constructs the bundle from its own telemetry and passes it
at creation; `Requests.finish` and `supervisor_placement.launch` then write
through `lines` without consulting the environment.

### 9.1. Archived cache-outcome history

Outcome history is written by the supervisor and maintained out of process. The
writer in `outcome_store` is the only process that appends to, truncates,
replaces or renames the active file; its file state machine lives in
`outcome_store_state`. In segmented mode `outcome_store_sealing` seals the file
at the `segment_bytes` high-water mark (12 MiB by default): it writes the next
sequence and the segment metadata, renames the active file into
`cache-outcomes.sealed/`, and installs a fresh header-only active file. An
empty store installs the header without claiming a sequence, so the sequence
series has no artificial first gap. A recorded counter of `MAX_SEQUENCE + 1` is
the writer's exhaustion marker: the writer stores `sequence + 1` after sealing,
so the reader accepts that value as readable state rather than damage, and the
next allocation still refuses with `OverflowError` once no name can be handed
out. `outcome_store_sealing` reports `archive_backlog` each time the sealed
directory reaches eight entries. `settle_loaded_store` is where a restart
enforces what an append cannot: a torn tail it cannot remove clears readiness
and publishes `save_failed` rather than appending above the fragment, an
oversized active file is sealed, an active file whose oldest record predates
the age cutoff is compacted, and a file whose loaded header predates the
current format is sealed in segmented mode (or compacted in legacy mode) so no
current-format row is appended beneath an older header. A store that stayed
small is not exempt from the age bound.

`outcome_archive_lock` takes a non-blocking exclusive `flock` on
`cache-outcomes.archive/archive.lock` for the whole run, and its headroom guard
refuses a run whose temporary files cannot fit; a second invocation reports
`busy` and exits 75 rather than waiting. There is no shared lock between writer
and archiver, so there is no lock ordering to get wrong.

Compression and verification stream in `outcome_record_stream`'s 64 KiB chunks
with at most one row buffered (`CHUNK_BYTES`). Peak memory therefore follows
the chunk size and the XZ preset, not the segment or the retained history.
`lzma` from the standard library supplies `FORMAT_XZ`, `CHECK_CRC64` and the
configured preset; `cache_outcomes_archive_preset` defaults to 6 and is
validated in the range 0 to 9. liblzma allocates its encoder dictionary through
Python's allocator, so the traced peak is about 98 MB at preset 6 and does not
move with the source; `BenchmarkReport.peak_rss_bytes` is the figure an
operator compares with a unit's `MemoryMax`. Measured on the development host,
a 12 MiB segment took 3.5 s at a 140 MB peak resident set, and a 100 MiB
segment took 33 s at 143 MB.

`outcome_archive_verify` writes and verifies a temporary archive before
publication: the XZ stream must reach its end with only four-byte-multiple NUL
padding, the record count, logical byte count and SHA-256 must equal the facts
accumulated while compressing the source, and `outcome_archive_rows` decodes
every row as a supported header or a valid record within the record byte bound.
A terminated row that does not decode is a `corrupt` fault. The final row of a
segment is held back until its newline status is known: an unterminated
fragment that does not decode is dropped as a torn tail and flagged
`had_torn_tail`, while an unterminated fragment that does decode is kept, so a
complete row whose newline never reached the disk is not lost. That tolerance
belongs to the sealed source, which the writer can leave torn. A published
archive is always terminated by `write_archive`, so `read_archive_facts`
refuses a torn tail there as `corrupt`: measuring the fragment would count
history the archive does not hold and misprice a trim planned against it. The
active store is stricter: `read_store` decodes only up to the last newline and
`outcome_store_tail.drop_torn_tail` removes any remainder before the next
append, scanning backwards in fixed-size chunks so the bound holds however long
the file is; a fragment that does decode is still discarded there, and the file
on disk matches the rows the reader accepted. `outcome_archive_encode` produces
the verified temporary archives and their sidecars. A fault in those bytes is an
`OutputFaultError`, a `SegmentFaultError` subclass that keeps the same closed
reason: the runner quarantines a segment fault but never an output fault, so a
readable source stays in place when the archiver's own temporary archive comes
out wrong, and the next run retries it. Publication then uses a private
`O_EXCL` temporary file, an `fsync`, a no-clobber hard link and a sidecar
written after the archive; the sealed source is removed only after the archive
and sidecar are durable. `outcome_archive_fs` owns the private filesystem
primitives and atomic state writes, descending a directory chain through
descriptors opened with `O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC`; a symlink, a
non-directory or a failed descriptor operation raises `UnsafePathError`, and
neither the successful nor the refused walk leaks a descriptor. Opening one
private file is the outcome store's `open_private_regular`, so the no-follow
and non-blocking flags and the close-on-failure rule exist once for both
subsystems; the archiver supplies the stricter validation that also refuses a
file owned by another account. A walk that may create a component syncs the
directory holding each new name into its parent before the walk returns, so a
retry after a failed sync still establishes the durability the first attempt
did not confirm; nothing on disk records that failure, so the sync is repeated
rather than assumed. `open_private_chain` and `open_private_chain_when_present`
return the descriptor they validated, and the callers that act on the directory
continue through it: `outcome_segment_scan.regular_files` lists a segment
directory and `remove_private_files` unlinks from it, both by descriptor and
never by re-opening the path, so a path swapped after validation cannot
redirect the listing or the removal to another directory.

`outcome_archive_files` owns the per-segment operations: archive, release,
heal, trim, delete and quarantine. `outcome_archive_reconcile` owns
`reconcile_duplicate`, which settles a sealed source whose archive was already
published. `outcome_archive_quarantine` performs the quarantine moves for files
a run cannot trust, and `outcome_archive_run` performs one plan entry by entry:
reconcile, stale-marker removal, sealed metadata repair, archive or in-place
trim, heal, orphan cleanup and eviction, each step credited to the entry it
names. A pass that returns before its eviction steps, because a segment fault
quarantined an earlier entry, records the quarantined history so the caller
rebuilds the plan from the store as it now stands rather than crediting steps
that never ran.

The segment contract is defined by `outcome_segments`, which owns naming and
layout only; `outcome_segment_sidecar` defines the record that describes one
verified archive or sealed source, together with its strict validation. Names
are zero padded to twelve digits so a directory listing sorts in append order:

- `cache-outcomes.sealed/segment-NNNNNNNNNNNN.jsonl` with a
  `segment-NNNNNNNNNNNN.jsonl.meta.json` sidecar written by the writer.
- `cache-outcomes.archive/segment-NNNNNNNNNNNN.jsonl.xz` with a
  `segment-NNNNNNNNNNNN.jsonl.xz.json` sidecar. The sidecar records the
  sequence, `salt_id`, record count, logical and physical bytes, SHA-256,
  observation times, `archived_at`, `xz_preset` and `had_torn_tail`.

`outcome_segment_inventory.read_inventory` is read-only and content-free; it
trusts a validated sidecar rather than decompressing an archive.
`Inventory.effective` prefers a sealed source over an archive with the same
sequence, because a crash can leave both and the source is authoritative until
reconciliation removes it. `outcome_segment_state.read_retention_floor` reads
`retention.json` into a `RetentionFloor` whose `state` names how the record was
read: `recorded` for a sequence this code wrote, `missing` when the store never
recorded one, `unreadable` for an I/O fault, and `invalid` for content that is
not the bounded integer document. A recorded sequence is reused as the run's
baseline; a missing record lets the baseline come from the history the store
has, while a damaged record keeps the lowest sequence any store can start at,
so a gap below the first survivor is still reported instead of being silently
raised over. `outcome_archive_state.retention_floor` derives the floor a run
records: it advances only past a contiguous deleted prefix. `write_floor`
installs `retention.json`, `write_report` installs the operation's report, and
`outcome_archive_persist.install_state` writes the floor first so the removal
records it explains are retired before the report describes the run. A failed
retirement is reported as `marker_cleanup_failed` and sets
`Maintenance.markers_cleared` to false; a report that cannot be installed is
reported as `state_write_failed`. A run that could not replace `retention.json`
leaves `retention-pending.json` instead, and every read merges the two records
and uses the higher valid floor, so a fault local to one file does not turn
completed deletions into reported gaps. The floor is why evicting old history
does not look like corruption, so the inventory reports a missing sequence only
at or above it. `outcome_segment_gaps.retained_gaps` names those sequences for
an operator; it stops at `MAX_GAP_SEQUENCES` and flags the list as truncated,
because a restarted counter would otherwise leave no ceiling on one report.

The `retain` operation is the timer-friendly half of the same contract. It
takes the same lock, plans from the same inventory and installs the same floor
and report, but it never compresses history: an `archive` run publishes XZ
archives, while `retain` trims a sealed straddler in place and only
recompresses an archive it must rewrite. A sealed source is plain JSON Lines, so
`outcome_sealed_trim.trim_sealed_source` streams the rows a trim keeps into a
verified private temporary beside the source, preserving each kept row's bytes
and newline, and publishes it with `os.replace` under the
`segment-NNNNNNNNNNNN.jsonl.trimming` marker. The marker records that the
source's metadata may describe bytes already replaced: a scan that sees it
reports the sequence as `sealed_replacing` and withholds its counts, and a
later run repairs the metadata from the file itself before trusting it.
Publication order is marker, rename, metadata, marker removal, so a stop
anywhere leaves a state the next run settles from the source rather than from
metadata. `outcome_sealed_metadata` owns the seal time an in-place rewrite
preserves and the metadata document it publishes; both `outcome_archive_files`
and `outcome_sealed_trim` use it. A trim that keeps no record removes the
source instead of publishing a header-only segment. A maintenance temporary in
the sealed directory carries the `retain-` prefix, and
`outcome_archive_cleanup.remove_maintenance_files` removes only names with that
prefix, so a concurrent seal's own temporary is never touched.
`outcome_archive_lock.require_same_device` refuses a store whose sealed and
archive directories sit on different filesystems: the removal record is
published by renaming the sealed source into the archive directory, and a
rename cannot cross filesystems. A rewrite that finds a stale marker, or a
sealed source whose metadata predates its bytes, plans a repair step the same
entry pass performs before the archive step.

Retention removes a sequence in two ways: a trim that keeps no row, and a
whole-entry deletion. Both record the removal in one atomic step:
`outcome_segment_removed.record_removal` renames the segment's own file to
`segment-NNNNNNNNNNNN.jsonl.removed`, then truncates the record, because its
existence is the evidence and the removal exists to reclaim the bytes. The
floor is installed only after the run completes, so a process that stops after
the rename leaves the next inventory a record: `retained_gaps` treats the
sequence as intentionally removed rather than missing, and the floor derivation
counts it as deleted once the store no longer holds it, so the sequence cannot
become a permanent gap. Records below a recorded floor are cleared once the
floor explains them. Because the rename IS the removal, a record cannot coexist
with a live copy: a failed rename leaves the segment in place and publishes
nothing, so there is no withdrawal step whose failure could leave a trusted
record behind. `reconcile_removals` refuses a record whose sequence the store
still holds (or cannot inspect) and reports the contradiction, rather than
trusting it or discarding the record of a real removal. A crash between the
rename and the companion cleanup leaves the record and any leftover metadata;
`_remove_removal_leftovers` retries the sealed cleanup for a recorded sequence
whose source and archive are both absent, and the orphan-sidecar handling
retires a leftover archive sidecar.

A firing's clock reading is guarded across runs. `outcome_archive_clock_guard`
reads the wall clock and `CLOCK_BOOTTIME` together with the boot identity, and
`is_skewed` compares the elapsed wall time with the elapsed boot time: a
difference of more than a day means the wall clock was corrected independently
of the machine, which is what a stepped real-time clock or a host whose clock
was reset by an operator looks like. `CLOCK_BOOTTIME` keeps counting while the
host is suspended, so a suspend alone moves both readings together and is not
treated as a jump. The decision is made before the lock so every report can
describe it, and taken again under the lock because another firing may have
recorded a newer baseline while this one waited. `ArchiveContext` carries
`clock_skew`, `suppress_age` and `clock_baseline_unreadable`, and
`outcome_archive_firing.Guarded` is the pair of that context and the reading
the firing must record. A skewed reading withholds age eviction for exactly one
locked firing while the capacity bounds still apply; the firing that met the
jump records its own reading, so the next firing compares against the moved
clock and evicts by age again. The baseline (`clock-baseline.json`) records the
boot identity, wall time and boot time, and `outcome_archive_clock_state`
distinguishes an absent baseline from one that could not be read: an unreadable
baseline applies the documented no-guard policy but sets
`clock_baseline_unreadable`, so the report shows that the guard did not run
rather than presenting the state as absent. A dry run reports the decision
without acting on it. A baseline write that fails marks the report
`clock_baseline_failed` when no other fault stopped the run; the write happens
after the run's trims and deletions, so it does not roll those back.

The interfaces a maintainer needs are small. `Trim` and `TrimWalk`
(`outcome_archive_trim`) decide a prefix trim and its byte allowance;
`composed_trim` measures the policy-dropped bytes first, so an allowance can
compose with a count or age rule and a rewritten source still fits it;
`PlanInputs` carries the moment, the active snapshot, the operation and whether
age eviction is suppressed into `plan_run`; `Retention` and `retention_steps`
(`outcome_archive_retention_plan`) turn one inventory's bounds into ordered
deletions and trims; `Done` and `narrow` (`outcome_archive_pending`) decide
which of a follow-up plan's steps an earlier pass already completed, failed or
proved absent, from values the caller supplies rather than by probing the
filesystem. `outcome_archive_run` performs the plan entry by entry, and
`outcome_archive_execute` owns the lock-time sequence: read one settled
snapshot, plan, perform, write the floor and the report, then measure again.

`outcome_history` is the read port over all three states.
`outcome_history_pin.pin_history` takes one consistent snapshot: it walks the
inventory's archived and sealed segments in ascending sequence, resolves each
to the file that actually holds its rows, reads its header, fingerprints it,
and freezes the active file's bytes. The default selection is the newest salt
domain, taken from the last document's header. `HistorySelection` also supports
a named `salt_id` or `all_salts`, and a corrupt segment raises
`HistoryFaultError` with a closed reason rather than yielding a short history.
A scan is repeated while it disagrees with the store it describes, up to
`HISTORY_ATTEMPTS`; `outcome_history_settle.is_settled` compares a fresh scan's
closed-segment signature with the pinned one, and `fingerprint` names a file by
device, inode and size, so a replacement is visible without reading content. A
history that never settles raises `unsettled`, and an archive listed by a
settled scan that has since vanished raises `vanished`, so neither a seal nor a
concurrent archive run can shorten what is returned.

`outcome_history_stream.open_history` wraps that snapshot in a `HistoryStream`,
which is re-iterable and decodes one segment at a time as the caller reads, so
a replay pass holds one segment's decoder state rather than every retained row.
A pass that finds a pinned segment replaced fails closed as `unsettled` before
yielding anything, and a domain the selection excludes is never decoded. The
frozen active bytes follow the store's committed-state rule rather than the
sealed segment's: a final row without its newline is the writer's append in
flight, which `read_store` never returns and the writer removes before its next
append, so the history stream holds it back too. H2 needs two passes over the
same rows, which is exactly what a re-iterable snapshot provides; H3 needs one
pass and keeps a running tally. `read_history` collects the stream for the
dataset snapshot, which holds every selected record by definition.
`DecodedStore.salt_ids` names every domain an `all_salts` read covered, oldest
first, which is what a report prints instead of attributing a spanning count to
the newest header. `outcome_history_args` defines the shared `--history`,
`--salt-id` and `--all-salts` options for the replay and dataset commands;
`--salt-id` and `--all-salts` imply history mode, and no flag keeps the
active-store-only behaviour.

`outcome_archive_report` defines the closed report vocabulary and the report
shape. Statuses are `ok`, `failed`, `corrupt`, `busy`, `no_headroom` and
`unsettled`. `outcome_archive_report_builders` owns the builders for
inspections and runs that could not complete: `dry_report` from a settled
inventory and active snapshot, `unsettled_report` for a store that never held
still, and `unfinished_report` and `after_work_failure` for a run that could
not start or measure its result. Each standalone builder takes the clock that
reads its finish time as a keyword argument; the two builders that already
receive the run's context read the clock that context carries.
`outcome_archive_settled` owns `settled_report`, which maps the `SettledStore`
an executed run measured into the same report, classifies the run's status and
tests whether retention still owes work. Every builder takes its finish time
from the same injected clock, which `RunOptions.clock` carries into
`ArchiveContext.clock`; `ArchiveContext.quarantine_token` likewise supplies the
random tag a quarantine name records, so both the report's timing and the
evidence naming are ports a test can substitute. The report names no path and
carries no raw exception text; the only path a run prints is an unreadable
configuration file, on standard error before the report exists.

### 9.1.1. The header floor is injected, not imported

The byte-budget rule rejects a `cache_outcomes_max_bytes` that could not hold
even the store's replacement header. `config_retention` takes the floor as an
argument instead of importing the serialization size itself:
`retention_rules(header_floor)` inserts the header rule when a floor is
supplied and omits it otherwise, and `config.load` and `config.validate` accept
the same keyword-only `header_floor`.

The composition edge supplies the value. `buildlimits/service.py` and
`buildlimits/outcome_archive_cli.py` both pass `header_floor_bytes()` from the
record encoder, so a supervisor start and a timer firing validate against the
same figure and neither configuration module depends on the record format.

The consequence is deliberate: a caller that omits `header_floor` gets every
other rule but not the header check. Tests and tools that construct a
configuration directly may omit it; production entry points must not.

`outcome_archive_codec` owns the JSON document a report is published in, and
`outcome_archive_exit` owns the process status: 0 for success, 1 for an
operational failure, 2 for usage or configuration, 3 for corruption that needs
an operator, and 75 for a temporary condition a timer should retry. Both are
adapters around the report model: `outcome_archive_state` and the command
render through the codec, and the command derives its exit status from
`RunReport.status` through the exit module.

`retry_notice.report_retry` writes the one line an operator sees when a reading
is retried: the operation, the attempt number and the closed reason, with no
path. `settled_snapshot`, `active_history` and `read_history` accept an
observer with that signature and call it at the attempt boundary; the archive,
dataset and replay commands pass `report_retry`, so a store the writer keeps
moving is visible in the journal rather than only in the final status.

`outcome_archive_events.publish_run` publishes one record when
`RunOptions.metrics` is set: an `archive` firing publishes `archive_run` and a
`retain` firing publishes `retention_run`, both carrying the status, reason,
action counts, failed sequences, elapsed seconds and one boolean per
maintenance step (`maintenance_state_written`, `maintenance_baseline_written`
and `maintenance_markers_cleared`) from the closed vocabularies. The
maintenance booleans are deliberately independent of the run-level reason: a
baseline or cleanup fault can follow another fault, and the reason alone would
hide it. `outcome_archive_cli` builds the port from the native journal sink
only when systemd supplies `JOURNAL_STREAM`, so a shell run stays silent and a
test run never writes to the host journal.

`outcome_retention_report` is the single derivation every diagnostic surface
uses. `RetentionLimits.of(policy)` describes the effective bounds, and
`measured_history(records, logical_bytes=...)` summarizes rows a caller already
holds. Both value shapes are pure and import no clock, filesystem or inventory
module, so they stay inside the domain's import closure.
`outcome_retention_history.retained_history(inventory, active)` combines closed
history and one active snapshot into a `RetainedHistory`; it owns the one
inventory dependency so the pure shapes do not acquire it. The status document,
`retention.json`, `last-run.json` and `last-retain.json` all carry these
shapes, so they cannot disagree about a policy. A `retain` firing writes
`last-retain.json` through `SegmentLayout.last_retain_file`, kept apart from
the archive firing's `last-run.json` so a timer can read either operation's
latest _persisted_ report without the other's history. They are not a log of
every firing: a run that could not install its state leaves the previous
document in place, so a failure that was never persisted is visible only in the
command's output and the journal. Neither shape is a cumulative recorder
counter or a journal query cap, and `complete=False` marks a count that is not
exact: an unmeasured entry leaves a lower bound, while a replaced active file
can leave rows counted in both sources. `outcome_archive_active.active_history`
performs the one bounded, read-only read of the active file. Its measured
length is the file's contribution to the byte budget and its row count is the
contribution to the record cap; the same snapshot feeds the archiver's
diagnostic `retained` document.

`outcome_archive_cli` is the timer-facing surface. `inspect` is a dry run by
definition; `run --dry-run` plans without taking the lock or writing state; and
`run` executes. All three accept `--store`, `--config` (default
`~/.config/buildlimits/supervisor.toml`) and `--json`. Both defaults are
resolved when the command runs: the configuration under the home in effect at
that moment, and, when `--store` is absent, the store the process environment
names through `store_path`.

The archive tests are `tests/test_outcome_archive.py`,
`test_outcome_archive_active.py`, `test_outcome_archive_active_budget.py`,
`test_outcome_archive_files.py`, `test_outcome_archive_repair.py`,
`test_outcome_archive_fs.py`, `test_outcome_archive_lock.py`,
`test_outcome_archive_plan.py`, `test_outcome_archive_plan_age.py`,
`test_outcome_archive_plan_bytes.py`, `test_outcome_archive_reconcile.py`,
`test_outcome_archive_retention.py`, `test_outcome_archive_settlement.py`,
`test_outcome_archive_report_settlement.py`, `test_outcome_archive_clock.py`,
`test_outcome_archive_verify.py`, `test_outcome_archive_cli.py`,
`test_outcome_archive_cli_defaults.py`, `test_outcome_archive_subprocess.py`,
`test_outcome_history.py`, `test_outcome_history_replacement.py`,
`test_outcome_history_settling.py`, `test_outcome_segments.py`,
`test_outcome_segment_inventory.py`, `test_outcome_segment_scan.py`,
`test_outcome_segment_sidecar_faults.py`, `test_outcome_segment_state.py`,
`test_outcome_record_stream.py`, `test_outcome_sealing_bounds.py`,
`test_outcome_store_tail.py`, `test_outcome_store_sealing.py`,
`test_outcome_store_sealing_durability.py`, `test_outcome_retention_config.py`,
`test_outcome_retention_compaction.py`, `test_outcome_retention_report.py`,
`test_outcome_retention_diagnostics.py`, `test_outcome_archive_reporting.py` and
`test_outcome_store_snapshot.py`; the store and startup fixtures the retention
tests share live in `tests/outcome_retention_helpers.py`.
`test_outcome_archive_subprocess.py` runs the installed console script, and the
`python -m` form, as separate processes, including two overlapping runs, and
shares its launcher and configuration with `tests/archive_cli_helpers.py`.
`tests/test_outcome_archive_bench.py` holds the reader's traced-memory test,
which streams a multi-megabyte segment under one mebibyte, and the tests that
pin the report's schema, its tracing ownership and the decodability of the
generated segment. `make outcome-archive-bench` runs
`buildlimits.outcome_archive_bench` and prints a JSON report with the source
size, record count, archive size, ratio, chunk size, peak buffered rows,
elapsed time, peak resident set, temporary disk and peak traced allocation; it
generates a representative segment through `encode_line` when `SEGMENT=` names
none, and reads the named segment when it does. A caller that is already
tracing keeps its own peak: the pass reports `peak_python_bytes` as zero rather
than resetting, or claiming, the caller's figure.

`tests/test_outcome_archive_memory.py` traces the archiver, the materializing
read and the streaming replay separately at 4,000 and 16,000 rows, so a fixed
cost that grows or an accumulating buffer both fail. Its second test generates
a 320,000,000-byte history and measures each real process's peak resident set
through `RUSAGE_CHILDREN`; it takes about two minutes, so it is skipped unless
`BUILDLIMITS_ARCHIVE_LARGE_MEMORY=1` is set. Run it after a change to the
encoder, the decoder, or the history stream.

## 10. Adapters

`rustc_main` passes its arguments through unchanged. `rustdoc_main` resolves
the real rustdoc with `rustdoc.resolve_rustdoc`, which runs
`rustup which rustdoc` through an injectable runner and refuses to resolve to
itself; every failure becomes `RustdocError`. `adapter.connect` dials through a
`Dialler` of injectable socket and sleep ports. `adapter.run` waits without
limit once queued, but gives up after `BUILD_LIMITS_UNAVAILABLE_SECS` when no
supervisor answers; a pre-recording `busy` refusal is retried with jittered
backoff under that deadline, through `timing.RetryWait`.

### Adapter retry and unavailability

A supervisor restart is invisible to a request that was not yet admitted. The
supervisor refuses what waits as `restarting` when it stops, and a connection
that closes or resets before `Admitted` means the same: nothing ran, so
`adapter_invocation.retry_request` reconnects. `Progress` records what the
supervisor had acknowledged, and a restart that interrupted a queued request
(`QueuedRestartError`) gives the next supervisor a fresh unavailability window,
because the wait was spent queued; one that did not (`RestartingError`) leaves
the original deadline in force, so a supervisor that only refuses stays
bounded. A connection lost after `Admitted` is a plain `AdapterError`, because
the compiler may have run. `adapter_replies` reads one reply and reports a
closed or reset connection, or a reply cut off mid-frame
(`framing.TruncatedFrameError`), as `SupervisorClosedError`.

`adapter._main` accepts the keyword-only `exempt_queries` switch, defaulting to
`False`; `rustc_main` enables it and `rustdoc_main` disables it explicitly.
After the admitted-scope check, the rustc path calls
`rustc_query.is_toolchain_query(argv, env, cwd)`. A match records the
outcome-only exemption and execs `groups.compiler_argv(argv)` with the shared
effective environment. An unrecognized vector goes through
`run(Invocation(argv, cacheable, env))`. Exempt exec failures keep the ordinary
adapter diagnostic prefix and failure status, and do not emit a second summary.

### 10.1. The adapter's environment contract

The adapter forwards the caller's environment verbatim, with one exception.
`toolchain_env.toolchain_environment(argv, env, cwd)` returns a new mapping in
which `<root>/lib` leads a non-empty `LD_LIBRARY_PATH` when the command, after
leading `sccache` layers, resolves to a real `<root>/bin/rustc` or
`<root>/bin/rustdoc` with a `librustc_driver-*.so` in `<root>/lib`. It mirrors
rustup's `set_ldpath` and differs only by leaving an unset or empty variable
alone; [ADR 002](adrs/adr-0002-toolchain-library-path.md) records why and cites
the rustup source.

Keep these rules when changing it:

- `adapter._main` computes the effective environment once and passes it to the
  already-admitted `os.execvpe`, the exempt `os.execvpe`, and
  `run(Invocation(argv, cacheable, env))`, so all three launch paths use the
  same environment. `Invocation` defaults its `env` to a snapshot of
  `os.environ`; `_request_once` copies the mapping it is given and does not read
  `os.environ`. The query classifier receives this explicit mapping and the
  single `cwd` snapshot; it never reads process environment implicitly.
- The helper must not run the compiler or rustup, because the compiler is what
  fails under the poisoned path, and it must not change `argv`.
- The supervisor, `group_compose`, `groups.launch_spec` and `launch` stay
  unaware of it: they forward the request's environment, and sccache's hash
  ignores `LD_LIBRARY_PATH`.
- Tests build fake toolchain trees with `tests/toolchain_trees.py`. The one test
  that runs a real compiler, `test_toolchain_library_path_real.py`, only asks
  for `--version` and skips when no installed toolchain fails to start under
  its rustlib path.

### 10.2. Lease descriptors

`lease_fds.close_on_exec(env)` reads `RUST_CLEANUP_LEASE_FDS` (the format
rust-cleanup's `lease_handoff.child_environment` writes: comma-separated
decimal integers) and sets `FD_CLOEXEC` on each named descriptor of this
process. `adapter.rustc_main` and `adapter.rustdoc_main` call it first, through
`release_and_warn` below, before rustdoc resolution, the toolchain environment
or any spawn, so an `sccache` client's auto-started server cannot inherit a
lease descriptor and pin the lease. It also removes the descriptors from the set
`descriptors` sends to the supervisor, so an admitted compiler does not
receive them.

Keep these rules when changing it:

- It only adds `FD_CLOEXEC`; it never closes a descriptor, because Cargo and the
  launcher hold their own copies and the kernel releases the lock with the last
  one.
- It changes no descriptor the variable does not name, and never one below 3.
  Unusable entries are returned for the caller to report and never raise; a
  closed descriptor is skipped silently.
- The report is a stderr warning, not a journal record: the adapter runs in
  Cargo's process tree, not under the supervisor's journal stream.
- `lease_fds.release_and_warn()` is what the adapters call, on `os.environ`;
  it warns about unusable entries and runs `release(env)`, which runs
  `close_on_exec` and then removes the variable from `os.environ`. The
  descriptors are close-on-exec in every descendant, so the numbers are stale
  there, and a descendant that reused one for a jobserver would otherwise have
  it marked close-on-exec. rust-cleanup's nested launcher reads the variable
  through `lease_handoff.inherited_lease_descriptors`, which checks each number
  with `fstat` against the registry's lock files, so it loses nothing it could
  have used.
- [ADR 019](adrs/adr-0019-lease-descriptors-close-on-exec.md) records the
  decision.

### 10.3. Rustc query admission

`rustc_main` may run a narrowly allow-listed query without requesting a compile
slot. `rustdoc_main` does not use this classifier. The contract and source
evidence are recorded in
[RFC 0003](rfcs/rfc-0003-toolchain-query-admission-exemption.md). The exemption
accepts one version query (`-V`, `--version`, or `-vV`, optionally with
`--verbose`), one or more allow-listed `--print=KIND` queries without an input
file, or Cargo's stdin-based target-information probe. The separate-value
`--print KIND` spelling is accepted only for direct rustc invocations. The
Cargo probe parser accepts recognized option/value pairs in any order, requires
stdin, the synthetic crate name, at least one crate type, and
`--print=file-names`, and permits additional allow-listed crate types and print
kinds. It rejects unknown tokens, repeated singleton fields, and duplicate
crate types or print kinds. The probe also accepts the reviewed `RUSTFLAGS`
families (lint levels, `-C link-arg`/`-C linker`, `-Z threads=N`, `--cfg`,
`--verbose`, `--diagnostic-width`) in any number and order. They live in
`rustc_probe_flags.py`, whose module docstring cites the pinned rustc, Clippy,
Dylint and Cargo sources justifying each. Add a family there only after the
same review. Never strip a flag, and never turn the grammar into a deny-list.

The module boundaries follow those grammars: `rustc_query.py` exports
`is_toolchain_query` and normalizes compiler argv; `rustc_query_workspace.py`
verifies workspace-driver identity; `rustc_query_grammar.py` recognizes direct
rustc version and print forms; `rustc_cargo_probe.py` owns Cargo's stdin probe
grammar; and `rustc_probe_flags.py` owns the flags that grammar tolerates.
These parsers remain private to adapter admission. They are not general
validation helpers for compile commands.

The compiler identity is either a basename of `rustc`, or exactly one
`clippy-driver` or `dylint-driver` followed by an inner executable whose
basename is `rustc`. If `RUSTC_WORKSPACE_WRAPPER` is present, the classifier
resolves both the configured wrapper and the invocation driver through the
public `toolchain_env.locate_executable` helper, follows symlinks, and requires
the same file. A missing, invalid or different resolved path keeps admission.
Only when the variable is absent does the closed driver-name allow-list
establish identity. Dylint with non-whitespace `DYLINT_RUSTFLAGS` remains
admitted because the driver appends those unclassified arguments. Unknown or
nested wrappers, argument files, input files, output redirection, compile
indicators, unsupported print kinds, and any unconsumed argument also remain
admitted.

The classifier strips leading caller `sccache` layers only to inspect the
compiler identity. The exempt execution retains recognized workspace drivers
and the inner rustc, but omits caller `sccache`: sccache v0.18.0 can connect to
or start its server before deciding that a query is not a compilation. The
supervisor-composed sccache path runs only after admission and is not involved
in the exemption. These rules keep the exempt path outside both token waiting
and cache-server waiting while leaving every uncertain invocation on normal
admission.

The pinned Rust, Clippy, Cargo and Dylint source findings, as well as the
sccache v0.18.0 client ordering, are documented in RFC 0003. These source pins
support the query classification; they do not establish the exact interval for
which Cargo holds `.package-cache` around each probe. Issue #115 measured that
span for Cargo 1.100.1: `.package-cache` is held across one bare `rustc -vV`
that fresh resolution issues, and across no `___` probe. RFC 0003 records the
observation and the two tests that pin it.

Before exec, the adapter records an outcome-only `adapter_finished` event with
outcome `exempt`. It has no wait or runtime fields, so it adds no samples to
the admission distributions. The exempt `os.execvpe` receives the same
effective environment as the already-admitted and normal admitted paths.

## 11. Tests

### 11.1. Layout and conventions

All tests live in `tests/`; pytest also collects the package's doctests through
`--doctest-modules`. Test modules are named `test_*.py`. Shared support modules
sit beside them and are linted like production code, so they raise
`AssertionError` or `TypeError` explicitly rather than using bare `assert`. BDD
scenarios live in `tests/features` with `pytest-bdd` step modules; Syrupy
snapshots live in `tests/__snapshots__`; journal fixtures and the two cache
backend stand-ins live in `tests/fixtures`. Host acceptance scenarios run only
when `BUILD_LIMITS_HOST_ACCEPTANCE=1`, because they create transient user units
on the developer's own manager.

### 11.2. Shared helpers

Use these before writing a new arrange step; extend one rather than copying it.

| Module                                    | Provides                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| ----------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `conftest.py`                             | `base_score` returns this process's `oom_score_adj`, leaves room for a test raise and skips near the upper limit. `RecordingSink` (with `of_event`), `metric_sink`, `metrics`, `telemetry` and `socket_pair` fixtures                                                                                                                                                                                                                                                                                  |
| `request_helpers.py`                      | `compile_request`, `connect_requester`, `crate_pending`, `recorded_request` and `refusal_from`                                                                                                                                                                                                                                                                                                                                                                                                         |
| `pool_helpers.py`                         | `FakePool`, `attach_pool` and `collect_grant`; the shared delivery check waits on either concrete backend and returns the unchanged identity                                                                                                                                                                                                                                                                                                                                                           |
| `descriptor_helpers.py`                   | `isolated` disposable-process runs, `open_fds`, `fill_table` and `still_open`                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `descriptor_guard.py`                     | `no_leaks`, the per-test leak guard, and `describe_descriptors`; see §11.5                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `skip_guard.py`                           | the `--fail-on-skip` option, which makes any skipped test fail the session; see §11.6                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `launch_helpers.py`                       | `plan`, `wait_reaped`, `outcome` and `clean_isolated_launch`                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `adapter_doubles.py`                      | `immediate_retry` and `script_adapter` for driving the adapter in-process                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `toolchain_trees.py`                      | `make_toolchain` and `make_shim`: fake toolchain and rustup-proxy trees that never run a compiler                                                                                                                                                                                                                                                                                                                                                                                                      |
| `journal_fixtures.py`                     | `journal_lines` (the shared record renderer), `journal_runner`, `fixture_query`, `priority_cases` (metric records and the priority each is sent with, from `fixtures/journal_priorities.json`) and the native `journal_receiver`                                                                                                                                                                                                                                                                       |
| `priority_capture.py`                     | `capture_lines(monkeypatch, *modules)`: replace each module's `log` and collect every line with its `Priority`                                                                                                                                                                                                                                                                                                                                                                                         |
| `unit_manager_double.py`                  | `unit_row`, `job_row`, `reply` and `manager`: a scripted `busctl` runner for the unit-fault reader                                                                                                                                                                                                                                                                                                                                                                                                     |
| `metrics_support.py`                      | `SwitchableSnapshot` and `unavailable_snapshot`: a cached-state reader a test can fail on demand                                                                                                                                                                                                                                                                                                                                                                                                       |
| `listener_helpers.py`                     | `watched_listener` (under `ListenerPressure` control), `unix_listener` (scoped) and `open_unix_listener` (caller-managed)                                                                                                                                                                                                                                                                                                                                                                              |
| `cache_recovery_helpers.py`               | `CacheState`, `gauges`, `fixture_cgroup`, `settle_transaction` and scripted managers                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `cache_recovery_harness.py`               | `Harness`, `HarnessFactory`, `harness_for`, `opened_recovery` and the admission seeding helpers                                                                                                                                                                                                                                                                                                                                                                                                        |
| `config_support.py`                       | `load_config_text(tmp_path, text)`: write a supervisor settings document and load it with `config.load`; used by `test_oom_config.py` and `test_config_priority.py`                                                                                                                                                                                                                                                                                                                                    |
| `cache_recovery_machines.py`              | `machine_for`, `metered_machine`, `scripted_machine`, `tick_phase` and `ScriptedCache`                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `admission_drain_helpers.py`              | `release_for(admission, active_compiles)`: select the groups `server_release.releasable` covers and apply them through `Admission.release_drained`; use it instead of the removed admission-side capacity method. `release_after_settle(watch)`: poll a watch twice, the settle period apart, when a test is about what a live release does rather than when it happens                                                                                                                                |
| `cache_recovery_systemd_world.py`         | `RecoveryWorld`, the isolated supervisor and waited builds behind the real-manager recovery scenarios                                                                                                                                                                                                                                                                                                                                                                                                  |
| `harness_processes.py`                    | `wait_for`, `start_adapter`, `journal_records`, `server_children` and host process observations                                                                                                                                                                                                                                                                                                                                                                                                        |
| `fake_cache_processes.py`                 | `start_bound` and `kill_and_reap`: the fake sccache and kache stand-ins' start-and-stop pair                                                                                                                                                                                                                                                                                                                                                                                                           |
| `kache_unit_files.py`                     | `start_kache_daemon`, the separately managed daemon a kache scenario points its groups at                                                                                                                                                                                                                                                                                                                                                                                                              |
| `kache_stray_fixture.py`                  | `stray_kache_scope`, `remove` and `named_kache_binary(directory, *, source, name)`: a kache-named process parked in a scope admission never held; the program to copy is required, and no coreutils applet is implied or provided by default                                                                                                                                                                                                                                                           |
| `graceful_stop_helpers.py`                | `RecordingGroups` and `build_running` for supervisor stop scenarios with one running group and one waiting request                                                                                                                                                                                                                                                                                                                                                                                     |
| `harness_status.py`                       | `HarnessStatus`, the status document, readiness and drain-fault queries                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `restart_world.py`                        | `RestartWorld.supervisor_draining_in(slots, drain_timeout)` starts a cached supervisor with the chosen stop-reporting timeout                                                                                                                                                                                                                                                                                                                                                                          |
| `status_render_states.py`                 | Fixed status documents and their expected summary lines for the status-render tests                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `host_check_marks.py`                     | `HostCheck`, `host_check_marks`, `decoded_document` and `end_process`: the collection and teardown rule both host checks share                                                                                                                                                                                                                                                                                                                                                                         |
| `sccache_host.py`                         | `sccache_host_marks` and private-server helpers for the opt-in real-binary check                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `kache_host.py`                           | `kache_host_marks`, a private daemon and the event and counter readers for the opt-in real-kache check                                                                                                                                                                                                                                                                                                                                                                                                 |
| `sccache_stats.py`                        | Test-only sccache 0.14.0 counter validation and redacted replay-window fixtures                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `systemd_harness.py`                      | Host acceptance `Harness`; `compile` and arbitrary-argv `invoke` share session and pipe handling. `HarnessOptions.drain_timeout_seconds` controls when stop reports become slow and blocked                                                                                                                                                                                                                                                                                                            |
| `cache_outcome_harness.py`                | Cacheable fake-rustc requests, scripted statistics and outcome-store observations                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `cache_outcome_sighting_systemd_steps.py` | Real-manager child-sighting and H2 replay scenario steps                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `systemd_harness_tokens.py`               | Read-only FIFO token counts for systemd acceptance tests                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `rustc_linter_acceptance.py`              | `LinterAcceptance` and `run_linter_acceptance` for held-pool Clippy and Dylint host scenarios                                                                                                                                                                                                                                                                                                                                                                                                          |
| `rustc_query_host_checks.py`              | Query and readiness assertions shared by host query and timing scenarios                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `rustc_query_host_observations.py`        | Compact host acceptance evidence and package-cache lock-wait observations                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `rustc_query_host_support.py`             | Private Cargo fixtures, held-token barriers and captured command output                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `rustc_query_probe_records.py`            | `ProbeRecord` and JSON-line parsing for completed timing-shim observations                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `rustc_query_support.py`                  | `cargo_probe` and `temporary_executable` for rustc query and property tests                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `rustc_query_timing_shim.py`              | Sibling-adapter timing shim with JSON-line probe records                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `package_cache_registry.py`               | `LoopbackRegistry` and `registry_project`: a one-crate sparse registry on loopback for package-cache scenarios                                                                                                                                                                                                                                                                                                                                                                                         |
| `package_cache_probe_gate.py`             | `ProbeGate`, whose `install` writes a `RUSTC_WRAPPER` that parks each Cargo probe, and `sample_locks`, which briefly takes each free package-cache lock to see which are held                                                                                                                                                                                                                                                                                                                          |
| `package_cache_timing.py`                 | `Timing`, the one clock and sleep a package-cache scenario polls with, and `ExitClock`, which stamps a process exit as it happens                                                                                                                                                                                                                                                                                                                                                                      |
| `package_cache_control_adapter.py`        | `install_unexempted_adapter`: the control adapter that admits every probe, without the query exemption                                                                                                                                                                                                                                                                                                                                                                                                 |
| `package_cache_scenario.py`               | `create_world`, `park_probes` and `gated_cargo`: real Cargo behind the probe gate with an isolated `CARGO_HOME`                                                                                                                                                                                                                                                                                                                                                                                        |
| `package_cache_knock_on.py`               | `Rig` and `run_knock_on`: hold the pool, block a second Cargo on `.package-cache`, release the probe                                                                                                                                                                                                                                                                                                                                                                                                   |
| `harness_units.py`                        | User-manager readiness, acceptance marks, transient unit control, `stop_units` and unit properties                                                                                                                                                                                                                                                                                                                                                                                                     |
| `harness_config.py`                       | `KacheSettings` and `write_config`, the supervisor document a harness runs against                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `admission_operations.py`                 | `StepResult`, `first`, `first_uncancelled`, `cancel` and `step`: the one generated-operation driver both admission property modules sample                                                                                                                                                                                                                                                                                                                                                             |
| `ranking_test_helpers.py`                 | `ranking_harness(factory, sink)` composes the actual label wiring over a recovery harness and records metrics without launching a compiler                                                                                                                                                                                                                                                                                                                                                             |
| `concrete_rustc.py`                       | `concrete_rustc(root)` creates an executable fake `rustc` at `root/toolchain/bin/rustc` that exits 0. The shim can wrap it. Creating it runs nothing.                                                                                                                                                                                                                                                                                                                                                  |
| `groups_helpers.py`                       | `FakeGroups` (with `on_place`, `advance` and `labels`, defaulting to `NO_LABELS`), a group registry that scripts whether placement succeeds                                                                                                                                                                                                                                                                                                                                                            |
| `kache_guard_helpers.py`                  | `fake_scope`, the `cache_processes` fixture, `observed_stray` and `journalled_lines` (a `JournalledLines` list that also keeps each line's priority) for the stray-process guard                                                                                                                                                                                                                                                                                                                       |
| `kache_stand_in.py`                       | `StandInOptions`, `start_ready_kache`, `await_ready`, `assert_stand_in_is_running` and `stand_in_failure`: a kache-named stand-in held open by a pipe, the bundled start seams (source, name, arguments, timeout, start hook) and the diagnostics its failure paths carry                                                                                                                                                                                                                              |
| `kache_harness_steps.py`                  | `KacheHarnessSteps`, the waiting and daemon steps the kache systemd scenarios share                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `supervisor_helpers.py`                   | `OneSlotScenario`, `one_slot_supervisor` (with its selectable port factory), `_empty_runner` and the `supervisor` fixture: scaffolding for direct-unit supervisor tests                                                                                                                                                                                                                                                                                                                                |
| `systemd_world.py`                        | `World`, `scenario_world`, `background_script` and `parent_script`: state shared by one systemd scenario's steps                                                                                                                                                                                                                                                                                                                                                                                       |
| `fake_rustc.py`                           | Scripted Rust compiler for the opt-in real-sccache and real-kache host checks                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `fake_kache_module.py`                    | The fake-kache fixture loaded by path, so in-process calls and the wrapper subprocess drive the same file                                                                                                                                                                                                                                                                                                                                                                                              |
| `fixtures/fake_kache.py`                  | The wrapper and daemon stand-in: `daemon run`, `daemon status --json` and the compiler relay. Leak mode reads `FAKE_KACHE_LEAK_DAEMON` (the marker), `FAKE_KACHE_LEAK_BINARY` (the executable to run) and, when set, `FAKE_KACHE_LEAK_FIFO`, on which the child blocks so it lives until killed; without it the binary gets `300`. The marker is published by replacement, and `_await_own_name` compares the unresolved `/proc/<pid>/exe` link, trimming the kernel's suffix for a deleted executable |
| `fake_kache_leak_support.py`              | `LeakRun`, `observe_leak`, `leak_environment`, `start_leak_wrapper`, `stop_wrapper_group`, `group_pids`, `ended` and `has_exited`: run the fake wrapper in its own session, wait for its marker and the compiler's readiness record, and remove the child, the wrapper and the group on every path                                                                                                                                                                                                     |
| `fixtures/fake_sccache_statistics.py`     | Fake sccache counter format and statistics-query behaviour                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `test_sccache_real_binary.py`             | Opt-in sccache 0.14.0 acceptance test; `_RefusalProbe` is local to this test and is not shared API                                                                                                                                                                                                                                                                                                                                                                                                     |
| `test_kache_real_binary.py`               | Opt-in real-kache acceptance test: health, a composed compilation and its miss-then-hit record                                                                                                                                                                                                                                                                                                                                                                                                         |
| `outcome_store_helpers.py`                | Store rows, salts and asynchronous writer outcomes for outcome-store tests                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `outcome_test_helpers.py`                 | `cache_key`, `launch_payload`, `clear_gate_event` and `older_document_row`: the row, key and event values the outcome suites build                                                                                                                                                                                                                                                                                                                                                                     |
| `outcome_version_helpers.py`              | `older_document_row`: an existing row reshaped to an older document's field table, derived from the encoder's own version map                                                                                                                                                                                                                                                                                                                                                                          |
| `predict_store_helpers.py`                | `record_events`: write one reading's rows to a store document and load the events back at a stated version                                                                                                                                                                                                                                                                                                                                                                                             |
| `predict_timing_helpers.py`               | `at`, `event`, `reviewer_stream`, `snapshot` and `config`: hand-built verified rows for the timing contract                                                                                                                                                                                                                                                                                                                                                                                            |
| `outcome_reading_test_helpers.py`         | `delayed_reading_rows` (one statistics reading over completed cached launches) and `outcome_rows` (a reading's keyed rows, its window summary excluded)                                                                                                                                                                                                                                                                                                                                                |
| `segment_test_helpers.py`                 | Segment fixtures with their version-specific field sets, so a test that claims an older document's behaviour writes that document's real shape                                                                                                                                                                                                                                                                                                                                                         |
| `sccache_outcome_observer_support.py`     | The launcher, toolchain and controlled-window drivers the opt-in real-sccache observer test runs against a live server                                                                                                                                                                                                                                                                                                                                                                                 |
| `outcome_shell_test_support.py`           | Pending statistics, fake server and writer ports for shell-loop tests                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `outcome_shell_group_helpers.py`          | `run_cached_group`: admit, launch, finish and clear one cached group through the shell's own hooks                                                                                                                                                                                                                                                                                                                                                                                                     |
| `outcome_store_fixture_helpers.py`        | Single-row reader fixtures and torn UTF-8 tails for outcome-store tests                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `outcome_sealing_helpers.py`              | Decoded store views and the writer harness the sealing tests drive                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `history_fixtures.py`                     | Generated multi-domain histories, observed-time views and a scan-then-seal interleaving for history tests                                                                                                                                                                                                                                                                                                                                                                                              |
| `archive_seal_helpers.py`                 | Seals a test performs at a chosen point inside an archive run, leaving the store as the writer would                                                                                                                                                                                                                                                                                                                                                                                                   |
| `append_ledger_helpers.py`                | A ledger that matches each fixture row to the writer's own answer, so a fixture never misreads a discard as a refusal                                                                                                                                                                                                                                                                                                                                                                                  |
| `archive_lock_barrier.py`                 | Runs the installed archive command parked at its own lock until the test releases it, for cross-process busy-status tests                                                                                                                                                                                                                                                                                                                                                                              |
| `process_hooks/sitecustomize.py`          | Start-up hook for launched interpreters: skips the disk flush and, on request, parks a run at its archive lock                                                                                                                                                                                                                                                                                                                                                                                         |
| `outcome_vocabulary_test_support.py`      | Shared outcome-token aliases for schema and metrics-sink contract tests                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `fizzbee_spike.py`                        | The scratch-directory `run_model` runner, output masking and error-graph readers                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `fizzbee_expectations.py`                 | `Expectation`, `check` and `paired`: what one run or a pass/fail pair must show, enforced per test                                                                                                                                                                                                                                                                                                                                                                                                     |
| `fizzbee_process_stubs.py`                | `spec` and `stub`: the specification and the record-keeping launcher the three process-adapter test modules share                                                                                                                                                                                                                                                                                                                                                                                      |
| `modelcheck_cases.py`                     | One expectation, result, configuration and trace of each kind, named once for the domain tests                                                                                                                                                                                                                                                                                                                                                                                                         |
| `modelcheck_doubles.py`                   | `FakeChecker`, `Verbatim` and `Restated`: recorded checker output replayed through the real parser                                                                                                                                                                                                                                                                                                                                                                                                     |
| `modelcheck_source_doubles.py`            | `FixedSource`: the model text and configurations a scenario hands the service, as values                                                                                                                                                                                                                                                                                                                                                                                                               |
| `modelcheck_scenarios.py`                 | The model text, the `Matrix` one model-check scenario builds, and the readers its steps use                                                                                                                                                                                                                                                                                                                                                                                                            |
| `modelcheck_cli_cases.py`                 | The command lines and expected exit statuses the CLI tests share                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `modelcheck_configuration_support.py`     | `MODEL` and `model_directory`: the model and configuration file every TOML-configuration test reads                                                                                                                                                                                                                                                                                                                                                                                                    |
| `modelcheck_service_cases.py`             | The model text, bounded configurations and checker doubles the service tests share, including `Answers`, `counterexample` and `mismatch`                                                                                                                                                                                                                                                                                                                                                               |
| `directory_state_test_helpers.py`         | `FileState` and `snapshot_tree`: the before-and-after record both read-boundary tests compare                                                                                                                                                                                                                                                                                                                                                                                                          |

_Table 4: Shared test helper modules._

Both host checks take their collection marks from `tests/host_check_marks.py`.
A backend supplies a `HostCheck` -- its marker, opt-in variable, binary name,
supported set and skip reasons -- and receives the platform guard, the opt-in
gate and the version probe from one rule, so the two backends cannot drift
apart in how they decide to run. A backend whose version reporting genuinely
differs should carry its own rule rather than bend that one.

`make test-sccache-host` sets `BUILD_LIMITS_SCCACHE_HOST_CHECK=1` and selects
the `sccache_host_check` marker. The real-binary test requires Linux and a
binary whose version is in the recorder's `SUPPORTED_SCCACHE_VERSIONS` set, so
adding a version there makes the check run against it rather than skip; pytest
skips that test when either precondition is absent. It compares its readings
with the committed JSONL fixture. Set
`BUILD_LIMITS_SCCACHE_REGENERATE_FIXTURE=1` to replace the fixture, then review
the resulting diff before committing it.

`make test-host-latency` sets `BUILD_LIMITS_HOST_LATENCY_CHECK=1` and selects
the `host_latency` marker, which only `tests/test_outcome_latency.py` carries.
Its p99 limits (5 ms tick lengthening, 1 ms append enqueue and 2 ms child
sample) are the quiet-host acceptance of ADR 007 and roadmap 3.1.2. They are
wall-clock figures, so run them on a quiet host, never on a shared CI runner;
`make test-sccache-host` does not select them.

`tests/test_request_label_sccache_host.py` runs under the `sccache_host_check`
marker and the `BUILD_LIMITS_SCCACHE_HOST_CHECK=1` opt-in variable, so
`make test-sccache-host` runs it, and it also needs a real `rustc`. It drives
the real sccache client and server over the per-request compiler shim (ADR 014)
with a private cache directory and server socket, and checks a cold miss then a
warm hit, four concurrent requests in separate directories labelled
`hit, hit, miss, miss`, a corrupted cache entry labelled `miss`, incremental and
`bin` requests labelled `declined` from their argv, and that a rustup proxy is
never wrapped. The `sccache-host` job in `.github/workflows/ci.yml` installs
the release tarball for sccache 0.14.0, verifies it against a checksum pinned
in the workflow, and runs `make test-sccache-host`. Bumping the supported
version means updating the pinned version and checksum there too.

`tests/test_cache_outcomes_per_request_systemd.py` (`make test-systemd-user`)
covers the same path through the real supervisor and scopes. Its fake sccache
server calls the shim twice for every request and a third time only for a
scripted miss, and the scripted `client_fallback` result drops the connection
so the client compiles in the group's own scope, which is labelled `not_cached`.

Two hermetic tests cover issue 107's concurrency criterion with a fake sccache
and the real shim. `tests/test_request_label_concurrency.py` holds eight groups
at a start barrier so none is quiet. `tests/test_request_label_overlap.py`
starts fourteen groups, six ahead of each completion, and keeps at least four
of the others blocked inside the compiler, each already reported as a compile
by its shim, while earlier groups complete and new ones join. It measures that
count at every completion and checks every group's label. Overlap is shown by
rendezvous rather than by timing; a negative control that makes the clients
take one lock must fail it, and another that uses the eight-group plans, where
only three groups compile, must fail the four-compile floor.

`tests/test_sccache_outcome_observer.py` runs beside that real-binary test
under the same marker and the same opt-in variable, so `make test-sccache-host`
runs both. It drives the recorder's controlled windows against a live server: a
cold then warm compilation must yield exactly one `miss` and one `hit`, a
concurrent pair must stay `unattributed` with `mixed_window`, a declined probe
must be `declined`, a stalled query must be `timeout`, and a restart between
the two boundaries must be `generation_changed`. Each case carries
`pytest.mark.timeout(180)`, because a live sccache can take that long to answer
under load; a shorter bound would fail the check for being slow rather than
wrong. Both tests skip unless the opt-in variable is set on Linux with a
supported binary.

`make test-kache-host` sets `BUILD_LIMITS_KACHE_HOST_CHECK=1` and selects the
`kache_host_check` marker. The test requires Linux and a binary whose version
is in `tests/kache_host.py`'s `SUPPORTED_KACHE_VERSIONS`, so adding a release
there makes the check run against it rather than skip. It starts a private
`kache daemon run` in its own session, composes a group through
`group_compose.compose_launch` and `Supervisor.groups.launch_spec` and compiles
one Cargo-shaped library request twice. The evidence is kache's own: the store's
`events.jsonl` must record a `miss` that ran the compiler followed by a
`local_hit` that did not, and `kache stats --json --full` must agree. The
`--full` flag matters, because plain `stats --json` starts a daemon when none
answers. The environment names no `KACHE_RUNTIME_DIR`, which is what puts the
event log beside the store rather than in a second directory, and health is
checked before and after the daemon stops. Both `1.2.2` and `2.0.0-rc.1` pass;
a new release is adopted by repeating that verification and adding it to the
set.

`tests/test_cache_outcomes_systemd.py` runs the recording shell with a scripted
fake sccache and checks miss/hit labels, the barrier gate, generation reset,
stalled-query admission, H3 replay and the status line.

### 11.3. Verification beyond examples

Hypothesis state machines check the admission core
(`tests/test_admission_properties.py`) and the recovery transaction
(`tests/cache_recovery_state_machine.py`, driven by
`tests/test_cache_recovery_properties.py`). The capacity rule has its own
property in `tests/test_server_release_properties.py`, whose generated ledgers
pin the release count, oldest-first order, owner count, monotonicity and
coverage. The same file checks `server_release.settled` against an oracle that
rescans the whole generated reading history, so a release on one low sample or
on a run that a gap should have broken fails. The recovery search asserts that
it reached every control event, so a run that never opened, stopped or
restarted the cache fails rather than passing vacuously. That reachability
assertion failed once under xdist load during the import and has not recurred;
treat a repeat as a signal to raise the search budget, not to delete the
assertion. The property in `tests/test_metrics_rank_report_properties.py` joins
several supervisors' running ranking totals and holds the report's figure to at
most their true sum, and to exactly that sum when every restart begins below
the total before it. CrossHair proves the contracts in
`tests/crosshair_contracts.py`. Snapshot tests pin rendered status, recovery
and metrics output; pair any new snapshot with semantic assertions for the
behaviour it represents.

The cache-outcome store has its own generated model in
`tests/test_outcome_store_machine.py`. It drives append, compaction, reload,
clock movement and salt replacement through the real writer, and asserts that
expiry, clock skew, torn-tail recovery and salt changes are reached. A
generated compaction check reaches the actual 10,000-record bound; named store
tests keep the filesystem fault cases readable.

`tests/test_outcome_loop.py`, `test_outcome_noninterference.py`,
`test_outcome_totality.py` and `test_outcome_null_shell.py` pin the poll order,
admission independence, failure boundary and default-off resource boundary. The
latency check is separately opt-in because its percentile thresholds are host
measurements; its p99 tick lengthening and append enqueue time are recorded
against the 5 ms and 1 ms limits.

The `outcome_store_helpers.py`, `outcome_store_fixture_helpers.py` and
`outcome_vocabulary_test_support.py` modules are test-only APIs. Reuse them for
cache-outcome store fixtures and token vocabularies; do not import them from
production code.

Tests marked `fizzbee` need the pinned model checker or the artefacts it wrote,
so they are opt-in: `tests/conftest.py` skips them unless
`BUILD_LIMITS_MODEL_CHECK=1`, and the skip reason names the variable. With the
variable set, a missing binary is a failure rather than a skip, because an
opted-in run that checked nothing must not report success. `make fizzbee`
installs the binary; run the tests with
`BUILD_LIMITS_MODEL_CHECK=1 uv run pytest -n 0 -m fizzbee`. `make test` never
runs them and stays hermetic. Every test that invokes the checker copies its
spec into pytest's scratch directory first, so a run leaves `models/`
untouched. A marked test that only reads what an earlier run wrote copies
nothing: `tests/test_model_check_e2e.py` judges the artefacts
`make model-check` writes to `.model-check/`, and the target owns the run.
`tests/fizzbee_spike.py` holds the shared runner, including the process-group
kill on timeout. `tests/test_fizzbee_spike.py` asserts the language and checker
behaviour RFC 0001 records, `tests/test_fizzbee_graphs.py` pins the artefacts a
run writes and the state counts the RFC quotes, and
`tests/test_fizzbee_fixtures.py` re-runs every captured class and compares its
standard output, exit status and error graph with `tests/fixtures/fizzbee/`, so
a checker version bump that changes any of them fails there. The three modules
are split this way because a single one outgrew the 400-line limit. The kache
test support is split on the same rule: `tests/test_kache_stand_in.py` holds
the stand-in's failure-path tests for `tests/kache_stand_in.py`, and
`tests/test_fake_kache_leak.py` holds the leak-mode tests for
`tests/fixtures/fake_kache.py`, with each module under the limit.
`tests/test_fizzbee_opt_in.py` pins the opt-in itself: which values enable it,
that a missing binary fails rather than skips, and that the marker is
registered. `tests/fizzbee_expectations.py` states what a run must show — the
`PASSED` line, the `FAILED` line for safety and deadlock failures, or the
separate `FAILED: Liveness check failed` line — together with the counts it
must explore and, where the question turns on it, the actions its
counterexample must step through, in one `Expectation` value. Each test then
reads as its property rather than as repeated boilerplate. A test that poses a
fairness or interleaving question as a pass/fail pair calls `paired`, which
runs both models in their own subdirectories and returns the failing run.

Summary mode has its own tests. `tests/test_journal_policy.py` decides
`JournalPolicy` and `SummaryTotals` from plain values, without a supervisor.
`tests/test_journal_placement_summary.py` places groups on a real supervisor,
during a stop as well. `tests/test_journal_store_events.py` and
`tests/test_journal_success_records.py` check the store counts,
`tests/test_outcome_resources_close.py` the shutdown drain,
`tests/test_metrics_cli.py` the command over summary records, and
`tests/test_journal_success_records_systemd.py`, which is opt-in as below, the
records a real journal holds in each mode.

### 11.4. Host acceptance

Scenarios marked `systemd_user` run the real supervisor under the developer's
own user manager, in uniquely named slices and units. Most use
`systemd_harness.Harness`, which primes a FIFO with tokens. The shared-pool
reclamation scenarios instead require `BUILD_LIMITS_DEDICATED_GUILD` to name a
dedicated one-slot Guildmaster character device. They reject the production
`/dev/guild` device and skip unless that dedicated device is supplied.

These scenarios are opt-in. `make test-systemd-user` sets
`BUILD_LIMITS_HOST_ACCEPTANCE=1`; without it, collection never contacts the
manager and the scenarios skip. They also skip where no user manager runs.

`tests/test_sccache_real_binary.py` and `tests/test_kache_real_binary.py` are
host checks of a different kind: each drives one real cache binary in a private
deployment, so neither needs a user manager and neither touches a shared store
or socket. Both skip unless their own environment variable is set, and neither
is part of `make test`, because both execute binaries whose behaviour is
outside this repository's control. Keep every path they create under
`tmp_path`; a host check that reached a real store would be measuring a
different deployment on every run.

`tests/test_graceful_restart_systemd.py` runs the operator's
`systemctl --user restart` against an isolated supervisor under a running
cached build, a waiting build, a live idle cache and a token that only a
stopped cache can release, and checks that every build finishes with its own
status. `tests/cached_unit_files.py` renders the fixture units from
`supervisor_unit_text` and `cache_unit_text`, and
`tests/test_unit_file_contract.py` pins the directives the restart relies on
against both the fixture and the user's guide. The unit-file edits a role needs
for a new behaviour must change the guide, the fixture and that test together.
`tests/restart_world.py` holds the world these scenarios share (and the `world`
fixture lives in `conftest.py`).
`tests/test_restart_during_placement_systemd.py` restarts the supervisor while
a scope placement is in flight, using `tests/busctl_shim.py`: a `busctl`
stand-in, put ahead of the supervisor's `PATH` through `Harness.path_prefix`,
that holds `StartTransientUnit` until the test releases it and records whether
the stop signalled it and what shared its control group. `Harness.kill_mode`
renders a different `KillMode` into the fixture unit, so one scenario proves
the unit contract (`mixed`: only the supervisor is signalled) and the other
proves the supervisor's own defence under the legacy `control-group` mode (the
request is refused as `restarting` and retried, never `launch-failed`).
`tests/cache_unit_fake.py` plays a cache unit through its states for unit tests
that need the order of the barrier, stop and start.

Use `Harness.invoke(argv, env=...)` when a host scenario must pass a compiler
argument vector directly to the adapter. It merges the optional environment
overlay with the harness environment and uses the same fresh session and pipe
setup as `Harness.compile`. Register each process's kill and
`reap_and_close_pipes` callbacks in the scenario's `ExitStack`.

`tests/test_rustc_query_systemd.py` proves version queries bypass a fully held
pool outside the compiler slice while real compile requests queue.
`tests/test_rustc_query_host.py` covers cold metadata, Clippy and Dylint
resolution against fresh crates; `tests/test_rustc_query_timings.py` records
direct compiler and driver query timings while the pool remains held. The
held-pool systemd test also verifies that an ordinary compile and an
unknown-wrapper query queue without execution, then finish after the barrier
compilers are released. Host scenarios use private Cargo homes and fresh target
directories. The Dylint host scenarios require the caller's prebuilt library
path and skip with an explicit reason when it is absent; they do not build a
driver or lint library.

`tests/rustc_query_timing_shim.py` runs the sibling adapter as a child with the
original argv and inherited standard streams. It writes one JSON line per
completed probe with argv, monotonic start and end, status and the effective
workspace-wrapper value. Keep that record schema aligned with
`rustc_query_probe_records.ProbeRecord` and the property summaries.

### 11.5. Closing what a test opens

A test that opens a descriptor closes it before it ends. Leaving the object to
the garbage collector is a defect, not a style choice: the collector runs
during whichever test the xdist worker is executing, so the next test finds
descriptors that are not its own and fails its descriptor baseline although it
did nothing wrong.

- **Own it with a context manager or a yield fixture.** Enter sockets, pipes,
  pools and supervisors into the `owned` fixture (a `contextlib.ExitStack`
  unwound at teardown), wrapping objects that only have `close()` in
  `contextlib.closing`. Obtain recovery supervisors from `recovery_harnesses`,
  which closes each harness it builds. A bare `harness_for(...)` call is for
  `with` blocks only.
- **Release a supervisor with `Supervisor.close()`.** A `Supervisor` holds
  reference cycles, so its selector outlives the test that built it. `close()`
  releases the selector, listener, token pool, signal self-pipe and request
  connections, and withdraws the process-wide `SIGCHLD` handler and wakeup
  descriptor. It is idempotent.
- **Close subprocess pipes.** Enter a `Popen` as a context manager, or close
  its `stdout` and `stderr`, after killing and reaping it.
- **Do not call `gc.collect()` to tidy up.** It hides which test leaked.
- **Keep the process, not just its identifier.** A test that starts a child
  owns it: keep the `Popen` and kill and reap it in a `finally`. A test that
  learns an identifier instead has to own the removal itself, and
  `ProcessLookupError` from the kill means the process was already gone, which
  is the outcome wanted -- never a failure.
- **Do not assert what a grandchild does from outside its parent.** A hosted CI
  runner tracks a job's processes through `RUNNER_TRACKING_ID` and reaps
  orphans, including a child detached into its own session, within a poll or
  two of the parent's exit. A grandchild is not reliably observable from a test
  that only started the wrapper, even while that wrapper is still running, so
  such a test passes on a developer's machine and fails on every hosted run of
  the same commit. Where a fixture must show something about a child it starts,
  let the parent make the observation and carry it in the fixture's own exit
  status, as `tests/fixtures/fake_kache.py::_await_own_name` does. Where a test
  must read a live process, have it start and own that process itself, as
  `tests/test_kache_guard.py` does. That test also holds the process open with
  a pipe it owns and waits for a readiness echo before reading `/proc`, so the
  process cannot exit between being started and being observed. Copy a
  standalone program for the name, not a coreutils applet: where coreutils is a
  multicall binary (uutils on Ubuntu 25.10 and later), a copied applet
  dispatches on its invoked name and exits before anything reads it.

The autouse fixture in the `descriptor_guard` plugin enforces this.
`descriptor_guard.no_leaks` suspends the cyclic collector for the length of one
test and compares `/proc/self/fd`, as (number, target) pairs, taken before any
function-scoped fixture is set up and after every one has torn down. A leak
fails that test at teardown and lists the descriptors. The comparison is local
to one process, so each xdist worker checks only itself, and with the collector
suspended the verdict does not depend on allocation timing. `pyproject.toml`
also turns `ResourceWarning` and unraisable-exception warnings into errors,
which catches objects freed unclosed by reference counting. The guard is
registered as a plugin (`-p descriptor_guard`), so it covers the package's
doctests as well as `tests/`. It brackets function-scoped fixtures only: a
session- or module-scoped fixture is set up before the baseline and torn down
after the comparison, so its descriptors are outside the guard and must be
closed by that fixture's own teardown.

### 11.6. Model checking

`modelcheck/` is a top-level package beside `buildlimits/` and outside the
wheel (ADR 008). It drives the pinned FizzBee checker over the admission model
and turns one run into a verdict. Run it through the module:

```sh
uv run python -m modelcheck check models/admission/coupling --fizz .tools/fizzbee/fizz
uv run python -m modelcheck drift models/admission/coupling
```

Model checking runs on x86-64 Linux, because the pinned release asset is built
for that platform, and `make fizzbee` installs it: the recipe needs `curl`,
`tar` with gzip support, `sha256sum` from GNU coreutils, and `flock` from
util-linux, and it unpacks the checker into the shared XDG cache so a second
run is a no-op. The
[users' guide's prerequisites](users-guide.md#prerequisites) state the same
requirements for a reader who is only running the checks.

The W1 suite has three model directories. The coupling model
(`models/admission/coupling`) checks S1, S2 and L4a. The transaction model
(`models/admission/transaction`) checks S2, L1, L3 and L4b. The priority model
(`models/admission/priority`) checks S2, Q3 and L2, and covers queue ordering
for issue #109. S2 appears in all three because each model restates token
accounting over its own state. Each model lives in its own directory because
`source_text()` concatenates every `*.fizz` file there; colocating models would
make the checker read them as one specification.

Each model omits production paths covered by the others and records them under
`[exclusions]` with a reason, so no single directory's drift report proves
coverage. `tests/test_model_drift.py` makes the union claim instead: it asserts
that the three mappings together cover every in-scope inventory item, that W1's
out-of-scope paths are among the agreed exclusions, and that every exclusion
gives a reason. An exclusion cannot stand in for a mapping: a path excluded by
all three models and mapped by none is reported as a gap. Subtracting every
exclusion from the inventory would hide exactly the loss the claim exists to
find.

The priority model is the queue's order and nothing else. It transcribes
`admission_selection.choose` and `Priority.take` over one token and a queue of
at most three requests, with a bypass limit of two (production defaults to
four; a small limit keeps the state space small while still letting a request
be bypassed more than once, refused further promotion and then served). Group
endings are one action, and the cache is absent, because priority changes only
which request takes a token and the coupling model already transcribes
composition. One ordinary request is tracked. Q3, the bypass bound of RFC 0002,
is checked twice: against every waiting request's counter and against
`tracked_overtaken`, which counts later arrivals admitted ahead of the tracked
request from queue positions alone, so a counter that drifts cannot hide a
violation. L2 is RFC 0001's queue progress: the tracked request leaves the
queue however many preferred requests keep arriving, under weak fairness of
token arrival (F5) and of group endings (F2). Counts saturate one above the
limit, because no decision reads a larger value and a count that grew for ever
would leave no cycle for a lasso to be found in.

Its matrix is `head` (S2, Q3, L2 hold; promotion, a bypassed request, a refused
promotion and an admitted tracked request are all reachable), two seeded faults
that remove the bypass guard (`head-no-bypass-guard` must break Q3 with a
finite path and `head-starved-ordinary` must break L2 with a lasso), and the
control `head-fifo`, whose limit of zero is the production default and which
must still make queue progress. The model does not cover the classifier or
wall-clock time; `tests/test_priority_class.py` and the Hypothesis machine in
`tests/test_admission_priority_properties.py` carry those.

The coupling model has a control for this change, `head-free-selection`. The
tracked request is first-in, first-out among its class by default
(`TRACKED_FIFO = True`), which the W2 liveness judgement needs. The control
sets it to false, so either class may be granted at every arrival, and requires
S1, S2 and L4a to hold with the probe `TrackedBypassed` reached. The bounded
safety argument preserves queue length and the cacheability of grants across
cancellations. It does not preserve waiter identity. L4a holds by construction.
Ordinary-request progress comes from the priority model's L2 under Q3.
[ADR 017](adrs/adr-0017-priority-admission-for-gating-compiles.md) gives the
mapping and its limits. Each control in `tests/modelcheck_matrix.py` maps its
subjects to the exact verdicts they must earn.

`check` exits 0 when every configuration meets its expectations, 1 when one
does not, and 2 when the tool itself failed; `--bounds` names the declared
bound set, of which only `routine` exists today — any other value is refused
rather than silently checked against the routine bounds, and 1.5.1 adds the
nightly table — `--only` narrows the report and the matrix traces
`--save-traces` writes, but not the exit status, which the full matrix still
decides, nor the fixpoint comparison, whose failed traces are kept for every
configuration; `--json` writes the records, `--fixpoint` adds the doubled-bound
comparison, and `--save-traces` rewrites the trace of each selected matrix
counterexample, and keeps each failed comparison's counterexample. It does not
delete a trace whose configuration now passes; that stale file is removed by
hand, because the tool deletes nothing it did not write. It also leaves an
existing trace alone when the new one carries withheld evidence: a
one-character credential in the run's environment withholds every decoded state
string containing it, so writing such a trace over a committed one would lose
model information the host cannot reproduce. The run prints the file it kept,
and the marker inside a trace written where no file existed says what was
withheld. An empty matrix, or a `--only` that matches nothing, is a usage error
rather than a vacuously successful run.

FizzBee truncates exploration at `max_actions` without printing a marker, so a
run that exhausted its bound can still report a pass. `--fixpoint` is the
documented defence: every configuration that should pass is run again at twice
its bound, and the two state counts must be equal. `make model-check` passes
it, so the nightly matrix enforces the comparison. The `min_states` floor in
each model's `configurations.toml` is a second, cheaper check: it is set to
half the measured count, so it catches a collapsed state space but does not
turn a legitimate model change into a failure.

A run whose evidence is unusable keeps what it can, bounded and redacted. The
adapter deletes the scratch directory as the call returns, so a graph that
cannot be read or parsed would otherwise leave nothing to diagnose; the
diagnostic carries the checker's transcript and the graph, each cut to 2,000
characters from each end with the cut stated — both ends, because the checker
prints its verdict, a `FAILED:` or `Error:` line, last. Both are
checker-written text that becomes a committed record, so
`adapters/fizzbee_redaction.redaction_for` replaces the scratch directory, the
launcher, the caller's home and temporary directories, and the value of every
credential-named variable — under the positional rules stated below, which
decide _where_ a short value is recognized — before the text leaves. The line a
verdict is read from — an `Error:` diagnostic or the marker a signal left — is
bounded on the same reasoning. A new path or credential the checker can print
belongs in that redaction rather than in a test-only exception.

Classification happens before any of that. A replacement is neither injective
nor type-preserving, so `fizzbee_process` parses the checker's own stdout and
graph first and only then calls `redact_result`; sanitizing the graph first
could turn `"b": 12` into invalid JSON, or make two distinct states compare
equal and change the ending a lasso is decided by. The one text that cannot be
classified first is the parser's refusal, which quotes the document it refused
and can hold a decoded credential, so `redact_result` redacts an `Errored`
detail as well as a counterexample's trace.

Redacting the text is not sufficient on its own, because a trace is rebuilt
from the graph after that text has been parsed. The checker is a Go program,
and its JSON encoder writes `<`, `>` and `&` as six-character Unicode escapes
that no needle derived from the value's Python spelling matches; a value
holding both an escaped quote and a literal non-ASCII character matches neither
of the two spellings Python produces. `adapters/fizzbee_trace_redaction`
therefore walks each decoded state after parsing and replaces the same values
again, and `fizzbee_process` applies it to every parsed result rather than only
to a failed one.

One residual remains, and it is pinned by a test. A one-character credential
embedded inside a longer token in free diagnostic text — `Error: prefix#` for a
credential of `#` — is not recognized and is recorded with the text. The
exposure is one character in a line of prose, and the alternative is to
withhold every diagnostic, so the residual is accepted and stated rather than
closed. The rest are rules that remove or withhold a value:

- A credential of two to five characters is replaced only where it stands alone
  — after `NAME=`, inside JSON quotes — so a short value does not rewrite the
  words it happens to occur in.
- A one-character value is replaced only where it is a value: after `=`,
  between quotes, or after the label the checker prints beside it (`token x`),
  and not in a count, so `CLAUDE_CODE_SESSION_ATTENDED=0` becomes
  `CLAUDE_CODE_SESSION_ATTENDED=<redacted>` while `Unique states: 4` survives.
- A decoded state string that is exactly the character becomes `<redacted>`,
  and one that still contains it after replacement is withheld, because a
  string is one value the checker produced and the character cannot be told
  from the text it was built from; the rest of the trace survives.
- Two state variable names that are withheld to the same marker are numbered
  (`<withheld…> #2`), because a dictionary built from the redacted names would
  otherwise keep only the last and lose a variable without saying so. A name is
  assigned once, on first sight in the trace, and reused in every later state,
  so a variable is not renamed when another appears, disappears or reorders.
- If a credential of two or more characters survives any replacement,
  `Redaction.retain` returns `WITHHELD`, and the record says the text was
  withheld rather than committing it.

One-character credentials are kept out of the survival check, because a bare
`0`, `1` or `x` occurs in nearly every transcript and withholding on one would
withhold the evidence a maintainer needs. That is why the residual above is the
one gap left: the character is replaced where it occupies a value position, and
withheld entirely from a decoded trace string, but free diagnostic text is not
a position the rules can see. Two or more characters have no such gap: the
survival check withholds the text they survive in. The mechanism itself is in
`adapters/fizzbee_replacements`; the module holds the substitution and the
survival check only, so "what must not be recorded" stays in
`fizzbee_redaction`. All of this is a reason an artefact is read before it is
committed, not a reason to trust one that was not.

The fidelity and exploration checks have different costs and run in different
places. `make model-fidelity` runs all three drift reports and the drift tests;
it compares text with an import of the production package, so it costs seconds
and runs on every pull request. `make model-check` explores all three state
spaces at the plan's bounds, writes `.model-check/<model>.json` and then judges
those artefacts with the `fizzbee`-marked tests; it costs minutes and runs
nightly. The nightly workflow is the only place the full matrix is expected to
run, so a property that fails there is a bounds or model regression rather than
a slow runner.

The package is a hexagon: the pure modules hold the policy, `ports.py` names
the collaborators, and everything outside them is where a process, a file or
`buildlimits` is touched. That outside is the `adapters/` package plus the two
driving adapters beside it: `cli.py` parses arguments and decides an exit
status, and `cli_outputs.py` is the half that writes — the `--json` artefact
and the `--save-traces` files. `tests/test_modelcheck_layering.py` walks the
pure modules' syntax trees so the boundary is checked rather than assumed.
Tests marked `fizzbee` need the real checker or the artefacts it wrote, and are
skipped unless `BUILD_LIMITS_MODEL_CHECK=1`; the behavioural scenarios instead
replay recorded output through the real parser, so a broken parser fails them
without the binary.

Three kinds of test are easy to confuse. A `fizzbee`-marked test either runs
the pinned checker (the spike and fixture modules) or reads the artefacts
`make model-check` wrote (the end-to-end and artefact suites); both are skipped
unless `BUILD_LIMITS_MODEL_CHECK=1`, and an opted-in run with a missing binary
or a missing or stale artefact fails rather than skips. The behavioural
scenarios replay recorded output through the real parser and need neither, and
the materializer checks read the models' text without running anything.
`tests/modelcheck_artefacts.py` is the one reader of the artefact layout, so
both suites share its definition of where a results file lives and when it is
too old to trust.

Under `make model-check` a skip is a failure: the target passes
`--fail-on-skip`, which the `skip_guard` plugin turns into a non-zero session
status, so an opted-in run that checked nothing cannot report success. The
ordinary `make test` run leaves the flag off, because suites for optional tools
and privileges skip legitimately.

Two different comparisons read a state count, and they answer different
questions.

The fixpoint comparison is the `--fixpoint` one. For each configuration whose
declared and doubled runs both passed, the `states` count of one is compared
with the other. Only a `Passed` run is compared: a finite or deadlock
counterexample's count records how far the search got rather than how large the
model is, and a lasso is not a pass either, so neither is compared here. A run
that errored is reported as a failure line instead. A configuration whose count
grew is printed as `grew` and makes the command exit `1`.

The matrix consistency check compares the runs of one configuration with each
other, not a configuration at two bounds. Each run strips a different set of
assertions, and stripping assertions must not change the state graph, so every
completed run of one configuration must report the same count. A mismatch is
reported as an `Errored` row naming both counts, because it means the runs
explored different models and the verdict describes a model the report does not
name. A finite or deadlock counterexample is outside the comparison, because
its count is the search's progress rather than the graph's size; a lasso's
exploration completed, so its count is comparable with a pass's. A run that
reported no count at all — an error or a stop, whose own detail says what went
wrong — leaves the whole configuration uncompared rather than merely dropping
that run: comparing the rest would claim an agreement the matrix never
established.

### 11.7. Waiting on file I/O

Every writer and archiver step ends in an `fsync`. On a shared host one flush
can wait seconds, and on a saturated disk much longer, so a test must never
read that latency as a fault.

- **Do not flush in tests.** The session-scoped `unflushed_disk` fixture in
  `tests/conftest.py` makes `os.fsync` return at once for the whole test
  process. A test cannot observe durability, only the order and failure of the
  calls, and the tests that assert those (`test_outcome_archive_fs*.py`) spy on
  or replace `os.fsync` themselves. A command a test launches as a separate
  process gets the same rule through
  `archive_cli_helpers.unflushed_environment`, which puts `tests/process_hooks`
  on its `PYTHONPATH`.
- **Wait for the writer with `WRITER_WAIT_SECONDS`.**
  `tests/outcome_result_waits.py` names the one finite bound for result, salt,
  snapshot and worker-exit waits. It is a hang detector below the 30-second
  per-test timeout, not a performance claim. Do not write a second, shorter
  bound in a test.
- **Prefer an event to a poll.** `worker_exited` joins the worker thread, and a
  test that needs to hold the writer uses `stalled_append`. A result and the
  status snapshot are separate publications, so a test that reads status after
  a result uses `wait_for_snapshot`, because a read between the two correctly
  reports `not_loaded`.
- **Bound progress, not duration.** `AppendLedger` restarts its bound whenever
  the writer answers a row, so a fixture of thousands of rows is limited by a
  stall and not by its size.
- **Let a failed wait say what the worker was doing.** Every bounded writer
  wait includes `worker_state` in its message: the stack the worker is parked
  in, or that it has exited. A stall on a busy disk, a dead worker and a lost
  answer then read differently. Add it to any new wait.
- **Assert a contract from the call, not a stopwatch.** The writer's
  one-second `close` cap is checked from the join it makes, because elapsed
  wall time on a loaded host says nothing about the bound the code applied.
- **Hold a real process with a barrier.** `tests/archive_lock_barrier.py`
  runs the installed archive command parked at its own lock, through the
  `tests/process_hooks` start-up hook, until the test creates a release file.
  Do not stop a process after observing it, because the run can finish between
  the two.
- **Bound a heavy property test where it lives.** A search that takes seconds
  on an idle host carries its own `pytest.mark.timeout` with the reason beside
  it, as the lifecycle and recovery properties do, rather than leaning on the
  30-second default.
- **Do not rewrite a scripted file that has not changed.** Every open for
  writing truncates, and that open can wait behind unrelated writes; the
  scripted cache double records what `cgroup.procs` holds and writes only on a
  change.

## 12. Static-analysis exceptions

Every exception is recorded in `pyproject.toml` with its reason; review the
reason when the code it names changes.

- **Skylos entry points.** The supervisor reaches several members through typed
  collaborators and dataclass-held owners that a static call graph cannot
  resolve. Each is named by its full dotted path under
  `[[tool.skylos.dead_code.entrypoints]]`, with the call path that keeps it
  alive. `df12-skylos prune` lists the entries that no longer hide a finding;
  run it after refactoring a named member or updating the df12-python-lints pin.
- **Prediction benchmark.** Every predictor is called through the `Predictor`
  protocol, so no static edge reaches the concrete classes. Its Skylos entry
  points name the protocol-dispatched methods of `LastOutcome`, `RollingRate`,
  `ExponentialRate` and `LogisticModel`, and the private `_sigmoid`.
  Serialization needs no entry: after the codec split the encoders are
  module-level functions that their callers name directly. Its duplication
  allowances cover matching import lists, the parallel dataset and benchmark
  CLI wiring, and the assertion idioms each prediction test suite repeats.
  Every entry and its reason is recorded in `pyproject.toml`.
- **Vulture.** Only `tests/` is scanned, so attributes that tests set and
  production code reads, mock configuration, runner doubles' `__call__` and the
  CrossHair contracts are listed in `ignore_names`; pytest-bdd steps and
  Hypothesis rules are exempted through `ignore_decorators`.
- **Duplication.** The shared Nose gate blocks every duplicated family. Real
  duplication is extracted into a helper (see §11.2); the remaining families
  are matching import lists, single-purpose fault doubles and short steps that
  recur across parallel scenarios. Each is listed under
  `[[tool.duplication_gate.allow]]` naming every location, so a further copy
  still blocks. Prefer a `path::name` key; a bare path key covers every unnamed
  fragment in that file, so add one only when no name is available. The
  outcome-shell test support has one such unit exception because the detector
  reports its two fake-port close-log fragments without unit names. The timing
  work added three kinds of entry: the type-checking preamble family, which
  names every module that guards its standard-library and domain annotations
  behind `if typ.TYPE_CHECKING`; this is the matching import-preamble family
  used by those allow entries. Two stop-report pairs have separate narrow
  import-preamble allowances: `tests/test_supervisor_startup.py` with
  `tests/graceful_stop_helpers.py` share supervisor, systemd and typing imports
  to build a supervisor, while `tests/test_stop_blocked_systemd.py` with
  `tests/test_restart_during_placement_systemd.py` share restart-world helper
  and systemd-mark imports. Only imports match in each pair; no scenario logic
  is shared. The store-to-snapshot import prelude shared by
  `tests/sccache_outcome_extraction.py` and `tests/predict_store_helpers.py`;
  and the row-builder call `tests/test_predict_evaluation.py` makes into
  `tests/test_predict_independence.py`'s helper. The prediction suites'
  matching assertion idioms are covered by the allowances described above.
- **Ruff per-file ignores.** `tests/sccache_outcome_extraction.py` keeps one
  waiver, `magic-value-comparison`, because its checked values are the measured
  counts one controlled sccache run must produce. Its `assert` waiver was
  removed once its requirements were raised explicitly through the shared
  `require` helper, so the checks survive `python -O`.
- **`modelcheck`.** The package needed no Skylos entry point and no Vulture
  name, and `make dead-code` passes with the exceptions here unchanged.
  `__main__.py` reaches `main` through its `__main__` guard and constructs the
  adapters inside a function `main` calls, so the call graph has no edge Skylos
  cannot follow; the two test-support modules are ordinary helpers whose every
  name a test calls. Its Ruff findings were each local to one line, so they are
  inline `# ruff: ignore[...]` suppressions with a reason rather than per-file
  ignores. Of its six duplication allowances, three are import lists shared
  with the modules named beside them, one is the pair of tests that must both
  judge through `_judge_row`, one is two builders that share only the numpy
  Returns section, and one is a single `Path.mkdir` call two unrelated helpers
  share.

## 13. Repository automation

The `.github/workflows` directory carries the CI, audit, coverage, mutation
testing and release workflows, and `.github/actions` holds the wheel-building
composite actions.

- `ci.yml` runs on pushes to `main` and on pull requests. It sets up Python
  3.14 and `uv`, validates the `Makefile` with `mbake`, then runs `make build`,
  `make check-fmt`, `make lint`, `make typecheck`, `make markdownlint`,
  `make audit` (skipped for Dependabot) and coverage through the shared
  coverage action.
- Both coverage workflows set `python-source: buildlimits,scripts`, keeping
  the pull-request measurement and main-branch ratchet baseline on the same
  scope. This measures application code and repository automation while
  excluding the test harnesses.
- `audit.yml` runs `make audit` weekly as the compensating control for the
  Dependabot bypass.
- `act-validation.yml` runs `make test WITH_ACT=1` to exercise the workflows
  locally under `act`.
- `mutation-testing.yml` runs mutmut over `buildlimits/` daily at 09:30 UTC.
- `model-check-nightly.yml` runs `make model-check` daily at 04:17 UTC and on
  dispatch: all three W1 state spaces at the plan's bounds, then the
  `fizzbee`-marked judgement. Its `timeout-minutes: 60` is the nightly
  tolerance, so a run that exceeds it is a bounds regression rather than a slow
  machine.
- `model-fidelity.yml` runs `make model-fidelity` on pull requests: all three
  drift reports and the drift tests, which compare the models with the
  production surface rather than exploring a state space.
- `release.yml` builds the pure-Python wheel when a `v*.*.*` tag is pushed and
  attaches it to the release.

Helper scripts follow the [scripting standards](scripting-standards.md):
Cyclopts for command-line interfaces, `cuprum` for external commands, `pathlib`
for paths and `cmd-mox` for tests that mock executables.

## 14. Spelling

`make spelling` regenerates `typos.toml` from the shared en-GB-oxendict
dictionary and `typos.local.toml`, then checks every tracked file. Never edit
`typos.toml` by hand; commit it when the gate regenerates it. Put narrow
repository-specific exceptions in `typos.local.toml`.

The builder requires Python 3.14 or newer, so the Makefile passes
`--python 3.14` to `uv tool run`; keep it when the interpreter matrix changes.

[rfc]: https://github.com/leynos/dev-env-rocky/blob/main/docs/rfc-concurrent-build-limits.md
[adr-011]: https://github.com/leynos/dev-env-rocky/blob/main/docs/adr-011-sccache-under-compile-admission.md
[adr-012]: https://github.com/leynos/dev-env-rocky/blob/main/docs/adr-012-compile-admission-collection.md
[adr-013]: https://github.com/leynos/dev-env-rocky/blob/main/docs/adr-013-compile-admission-metrics.md

## CodeScene coverage publication

Main owns CodeScene (CV-005). Nothing a pull request can start talks to
CodeScene or holds its credential.

- **Pull requests** (`.github/workflows/ci.yml`) run the tests, then measure
  coverage and ratchet it with the shared `generate-coverage` action over
  `buildlimits` and `scripts`. The report is not uploaded anywhere.
- **Main** (`.github/workflows/coverage-main.yml`) is the one publisher. It
  runs on each push to `main` and on manual dispatch (which must target `main`:
  the `codescene` environment, whose deployment policy admits `main` alone,
  refuses a dispatch from any other branch before the job runs). It generates
  the same coverage, writes the ratchet baseline that pull requests compare
  against, and uploads through the shared `upload-codescene-coverage` action.
  With no `CS_ACCESS_TOKEN` in the environment, the upload step is skipped and
  a separate step writes a warning, so the run still succeeds and the publisher
  works before a CodeScene project exists. The token belongs only in that
  environment: a repository- or organization-level `CS_ACCESS_TOKEN` is
  available to workflows outside it, and the publisher falls back to it, so
  move any such copy into the environment and delete it.
- **Known exception.** Merges made with `GITHUB_TOKEN`, such as Dependabot
  automerge, fire no push event, so they reach the publisher only through a
  later push or a manual dispatch. A manual dispatch uploads coverage but does
  not save the ratchet baseline, which the shared action writes only on a push
  to `main`; pull requests keep comparing against the older baseline until a
  later push advances it.

The `generate-coverage` selection in both workflows must match field for field
(`python-source`, format and interpreter), and `.github/cv005.toml` repeats the
`python-source`.

### The CV-005 contract check

`make test-workflow-contracts` runs the shared `cv005-contracts` checker
against this repository's workflows. `make all` includes it, and CI runs it.
The checker is fetched from the `leynos/shared-actions` commit named by
`CV005_CONTRACTS_REF` in the `Makefile`, so the first run needs network access.
Always pin a full 40-character commit: a fix to the contract arrives as a pin
bump, never as a local copy of the rules. The command exits 0 when every clause
holds, 1 with one `clause: message` line per violation, and 2 when the tree or
the configuration cannot be read.

### Token pool contract

The service uses `config.load_with_source` to get validated settings and the
file they came from. A missing source triggers the fileless notice. A file
created after loading cannot change that decision. Other callers can use
`config.load` for settings alone. The shared runtime path functions live in
`runtime_paths` and remain available through `config`.

The service passes `pool_factory.open_pool` to `Supervisor.start`. The
supervisor opens the pool only after the restart barrier and cache accounting
succeed. Alternate composition roots can supply a factory with the same
contract. Keep backend selection in the factory and grant handling in the
supervisor.

`buildlimits.pool_port` defines `PoolPort`, `Token`, `PoolFailure` and the
`PoolEvent` union. The supervisor owns this port. Its `wake_fd` is registered
with the selector, `request()` starts one outstanding demand, and
`collect_grants()` collects grants or terminal errors without blocking the
event loop. `give_back(token)` returns the original opaque bytes exactly once
and raises `OSError` for an invalid return. `budget_is_valid()` checks
continued budget identity. The local pool has no device to inspect. Guildmaster
compares the open device with the configured path. A different identity and an
unsuccessful filesystem read both make the supervisor unhealthy, but only the
former proves replacement. The health check records the cause. `close()`
releases adapter resources after shutdown accounting.

`LocalPool` supplies a budget for one supervisor through an in-memory ledger
and nonblocking pipe. Its optional `grant_identity` callable supplies opaque
bytes for deterministic tests. Duplicate active identities fail delivery. A
generation prefix prevents stale returns after identity reuse without retaining
released grants. Production uses random identities. `TokenPool` supplies
Guildmaster grants through its blocking reader thread and selector wake pipe.
Neither adapter chooses queue order or cache composition.

`supervisor_polling.PoolDelivery` supplies the admission ledger, cache watch,
effect handler, metric emitter and health handler to the pool dispatcher. At
grant delivery, `supervisor_polling.deliver` samples cache permission and
passes the required `cache_permitted` keyword to `Admission.token_arrived`.
`DENIED` selects direct work and `UNOBSERVED` returns an unassigned grant after
an observation failure. A failed observer marks admission unhealthy with its
exception class in the diagnostic, preserving the grant return even if refusing
queued requests or terminating running groups fails. Permission changes during
a pending read therefore affect the delivery decision.

The [pool selector](users-guide.md#choosing-a-token-pool) is `pool_backend`.
Legacy files select Guildmaster unless they explicitly opt into local admission.

The configuration boundary has two stages. `config.from_mapping` applies the
legacy-file backend default and checks supplied types and conflicting keys.
`config.validate` checks ranges after construction for every source. Fileless
`config.load(None)` preserves the local default, so parsing a legacy file never
silently divides its previously shared budget.

A cache-permission observation failure emits `pool_failure` with the bounded
`operation=cache_permission`, followed by the unhealthy journal diagnostic. The
diagnostic names the exception class and omits its potentially sensitive
message. The existing grant-return guarantee also applies to this failure.

`request_observation.ObservationGuard` protects completion records and gauge
observations only. Each exception emits `observation_failure` with a fixed
operation label. The first fault per operation per supervisor also writes a
warning naming the error class. Neither channel carries the exception text. The
guard shares the request table's warning budget and metrics port. Keep control
effects outside it so a failed observation cannot skip a grant return.

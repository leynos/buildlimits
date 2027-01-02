# Architectural decision record (ADR) 003: bounded restart tracing

## Status

Accepted on 2026-10-20. Use OpenTelemetry spans for scope placement and
supervisor-restart retries, exported as bounded native journal records.

## Date

2026-10-20.

## Context and problem statement

PR 21 fixes a restart that interrupts a transient-scope placement. Its metrics
show aggregate restart retries and supervisor health changes, but do not show
the duration and outcome of one placement or retry episode. The configured PR
observability check requires traces at process boundaries. Tracing must remain
local to the host, avoid request data, and never change compiler admission.

## Decision Drivers

- Record the placement and retry boundaries with actual OpenTelemetry spans.
- Keep the output useful with the existing native journal transport.
- Exclude compiler payloads, paths, credentials, raw errors and user-provided
  identifiers.
- Make SDK and exporter failures observational only.
- Keep local spans enabled under exporter-only sampler settings, while
  retaining the SDK's explicit `OTEL_SDK_DISABLED=true` opt-out.

## Options considered

### Option A: keep the existing metrics

The existing counters remain useful for aggregate rates and health transitions,
but cannot provide per-operation elapsed time and outcomes. The configured
observability check also does not accept them as traces. Rejected.

### Option B: export OpenTelemetry spans over OTLP

The [OpenTelemetry Python instrumentation guide] and [exporter guide] recommend
standard SDK instrumentation and OTLP exporters for applications that have a
collector. This service has no collector contract or endpoint configuration;
adding one would create a network dependency and an operator migration
unrelated to the restart fix. Deferred until the project has a collector to
target.

### Option C: export bounded spans to journald

Use the OpenTelemetry SDK to create spans and a small synchronous exporter to
write their bounded fields through the existing non-blocking native journal
socket. Chosen.

## Decision outcome / proposed direction

The supervisor records one `scope_placement` span for each placement. The
adapter starts `adapter_restart_retry` only after it encounters a restart and
ends that span at admission, retry exhaustion, failure or cancellation. The
adapter initializes the SDK lazily. The exporter records operation, elapsed
milliseconds, outcome, failure category, stop mode, retry attempt and generated
fixed-width trace identifiers. It accepts only fixed vocabularies and capped
numeric values, and drops telemetry failures without affecting the operation.
The private provider uses the `ALWAYS_ON` sampler, so an `OTEL_TRACES_SAMPLER`
value such as `always_off` cannot silently erase local journal records.
`OTEL_SDK_DISABLED=true` remains an explicit opt-out and makes the provider
produce no-op spans without treating deliberate disablement as an export
failure, as defined by the [SDK environment variables specification].

The SDK exporter depends on a module-private `_TraceSinkPort` with only an
`emit_trace(record)` operation. The production `JournalSink` implements this
port. Export dispatches through the injected instance so a recording or wrapped
sink keeps its own behaviour. Keep this port local to span export; it is not a
general journal or metrics interface.

Trace records use `BUILD_LIMITS_TRACE_*` fields and are queried directly with
`journalctl`; `build-limits-metrics` continues to read metric events only.

## Addendum: successful placements are summarized

No command reads placement spans, and on a busy host one per compile was a
large share of the journal. By default a placement that succeeded in under one
second, outside a stop, now writes no span; the `gauges` record counts it.
Every other placement, and every adapter span, is written as before.
`journal_success_records = "each"` restores the span for every placement.

One object, `JournalPolicy` in `journal_success`, is built from the setting and
decides, from plain values, whether a placement, a store result, a ranking
event or a quiet-point decision is summarized. It alone holds the one-second
threshold. `SummaryTotals` in `summary_totals` keeps what the next `gauges`
record carries instead, and `supervisor_composition` gives the policy and the
totals to the ranking emitter. `tests/test_journal_policy.py` decides both from
plain values, `tests/test_journal_placement_summary.py` covers placements, and
`tests/test_journal_success_records_systemd.py` reads a real journal in each
mode.

Reports older than this change read `outcome_store` summaries as single results
and undercount without saying so. From this version a summary carries
`record_shape`, and the report counts records of a shape newer than its own as
`newer_shape_records`.

`supervisor_placement.launch` still takes the whole supervisor. One placement
works across the clock, the tracer, the group table, the requests, the
admission books, the routine lines and the recorder, applies the effects of a
failed launch through the supervisor, and hands it on to the shutdown, dispatch
and stop-mode helpers. Naming each as a parameter would move the same list to
its one caller. The summaries, which this change added, are passed in.

### Readers of the per-request records

Each row lists what the code reads. The outcome archive reads the outcome
store, not the journal, so it reads none of these records.

| Record             | `build-limits-metrics`                                                                                           | Prediction observer accounting                                                                                        | Priority table and documented queries                                       |
| ------------------ | ---------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------- |
| `request_admitted` | `cache_path` (routing paths, fallback ratio, coverage denominator)                                               | `cache_path`, `cache_backend`, and one request per record                                                             | routine priority                                                            |
| `request_finished` | `outcome`, `reason`, `cancellation`, `wait_seconds`, `runtime_seconds`, and `priority_class` (priority sections) | none                                                                                                                  | `err` when `reason` is `launch_failed`, so `journalctl -p warning` shows it |
| `cache_outcome`    | `cache_result`, `outcome_attribution`, `outcome_reason`, `child_sighting`                                        | `cache_result`, `outcome_attribution`, `outcome_reason`, `crate_origin`, `record_omitted`, and one outcome per record | routine priority                                                            |

Ranking's two records carry no request identity, and `gauges` repeats their
running totals, so they are summarized:

| Record                | `build-limits-metrics`                                                                                                      | Prediction observer accounting | Priority table and documented queries |
| --------------------- | --------------------------------------------------------------------------------------------------------------------------- | ------------------------------ | ------------------------------------- |
| `shim_rank_fallback`  | `shim_rank_fallbacks` (ranking section), read from `gauges` in summary mode; `shim_rank_reason` is read by no command       | none                           | routine priority                      |
| `rank_report_failure` | `rank_report_failures` (ranking section), read from `gauges` in summary mode; operation and category are read by no command | none                           | routine priority                      |

Ranking occurrences are journalled one by one only with
`journal_success_records = "each"`. In summary mode the first of each kind is
logged as a warning, which does not wait for a summary, and all are counted in
`gauges`. A supervisor that crashes loses what was counted since its last
`gauges` record, and a refused record is covered by the next one. A query
window differs at each edge by what one summary holds, also when that summary
is not yet written. Store and placement totals match over a whole workload.
Ranking totals do not: each counts from its supervisor's start, so they remain
a lower bound across restarts even when a query covers the whole workload. A
restart whose first reported total is not below the previous supervisor's last
cannot be seen. This is accepted: the records deliberately carry no process
identity. The two modes record a total at different moments, `each` at every
occurrence and `summary` only on `gauges`, so across a restart they can report
different figures. The report had no ranking totals before summaries, so they
are not among the totals the two modes must agree on.

The queries in the users' guide select by unit, source or priority, and none
names one of these events.

Decision: the three records are not merged.

- `request_admitted` is the only journal evidence of a request that never
  finishes: one running when the supervisor is killed, or one that hangs. A
  record written at completion would lose it, and the coverage figure's
  denominator with it.
- `cache_outcome` is written when attribution is known, which can be after the
  request has finished, and only in `record` mode. Holding `request_finished`
  back for it would delay a terminal record, and lose it with the outcome if
  the supervisor stopped first.
- `request_finished` also covers requests that were refused or cancelled before
  admission, which have neither of the other two.

## Goals and non-goals

### Goals

- Explain how a restart affected one scope placement and its subsequent retry.
- Keep trace output bounded, local and independent of compiler input.

### Non-goals

- Send traces to a remote collector or provide distributed trace storage.
- Replace the aggregate metric schema or its reporting command.

## Known risks and limitations

- Journald rate limits and retention can lose trace records.
- Trace identifiers correlate spans only when a future consumer reads these
  journal fields; no current reporting command reconstructs traces.
- The OpenTelemetry SDK is a new runtime dependency. The adapter imports it
  only when a restart retry needs a span.

## Architectural rationale

The SDK supplies standard span lifecycle and identifiers, while the exporter
uses the existing non-blocking output boundary through the narrow injected sink
port. Fixed attributes keep the trace schema separate from request state and
let exporter failures remain outside admission and compiler result handling.

[OpenTelemetry Python instrumentation guide]: https://opentelemetry.io/docs/languages/python/instrumentation/
[exporter guide]: https://opentelemetry.io/docs/languages/python/exporters/
[SDK environment variables specification]: https://opentelemetry.io/docs/specs/otel/configuration/sdk-environment-variables/

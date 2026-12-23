# Architectural decision record (ADR) 015: fault priorities in the journal

## Status

Proposed. The decision is implemented on the issue #110 branch; accept this
record when that work merges. It extends the field vocabularies of
[ADR 013](adr-0013-cache-outcome-timing-and-correlation.md) and the
routine-line policy of [ADR 009](adr-0009-supervisor-gauge-snapshots.md)
without changing either.

## Date

2026-12-10.

## Context and problem statement

On the development host, over the seven days to 2026-12-10,
`buildlimits-supervisor.service` wrote 7.68 million journal lines and none was
at warning priority or above. Real faults went unflagged: 78 recovery
transactions in two days, and a nightly archive that failed three nights
running while its own report said only `status: failed`. The usual first check,
`journalctl -p warning`, saw none of it, because every record was written at
priority 6.

## Decision outcome

Give each operator-relevant state a syslog priority that matches its meaning,
and write it through the records that already exist:

- the native metric records carry journald's `PRIORITY` field, chosen from the
  record's own event and token or counter fields by one table in
  `buildlimits.journal_priority`;
- the supervisor's diagnostic lines on standard error carry a leading `<N>`
  that systemd parses when standard error is its journal stream. The prefix is
  applied only to that stream, so a terminal or a file never shows it.

Warning marks a fault or recovery that opened, and err marks one that needs an
operator. Notice marks a fault that cleared or a recovery that completed.
Everything else stays at info. The users' guide holds the operator-facing table
and a test requires it to list every rule in the code.

The change adds no line and no identifier-bearing field. The identifier-free
vocabularies of ADR 013 are untouched: the priority is a function of tokens and
counters, never of a request, path or group identifier. The one new field is
the counter `oom_rank_refusals`, described under Consequences.

## Options considered

- **New fault lines at warning priority.** Rejected: it adds volume to a journal
  that already holds 35,000 lines an hour, and it duplicates a record the
  supervisor already writes.
- **A separate fault event.** Rejected for the same reason, and because it
  would need a new vocabulary entry for every fault.
- **A priority argument from every emitter.** Rejected: every emitter would
  have to carry the policy. `Metrics.emit` consults the one table itself, while
  the record is still an event and bounded fields, and passes the resulting
  `Priority` to the sink, which only writes it. A test proves the table covers
  the whole event vocabulary.
- **A typed fault vocabulary beside the schema.** Rejected: the schema's events,
  tokens and counters already are the vocabulary, and a second set of fault
  states would have to be kept in step with it. The policy does, however, read
  the schema's own names and types rather than wire text: `metric_priority`
  takes the event name and a mapping of unprefixed field names to values, with
  counters already integers. `metric_priority.metric_facts` is the one place
  that parses a counter, and a counter that is not plain ASCII digits within
  the schema's width reaches the policy as `None`, which never matches. No code
  reads a `BUILD_LIMITS_*` key to decide a priority.

## Consequences

- A new event must be added to the priority table or declared routine, or the
  exhaustiveness test fails.
- The table is stateless, so it cannot see repetition. An `unsettled` archive
  run warns every time; two consecutive nights show as two warnings. A fault
  that repeats once per compile is the exception: each `oom_rank_failure`
  record carries its running count in `oom_rank_refusals`, and the table warns
  on the first and on each multiple of 100, so the table stays stateless while
  a refusal storm cannot flood `journalctl -p warning`.
- States not named stay at info. A cache that is unreachable, a stray kache
  process and a reclaimed interrupted recovery are warnings because the
  supervisor already writes a line for each; load readings and retention trims
  stay at info because a healthy host produces them.
- `build-limits-status` reads failed buildlimits units and pending jobs from the
  user manager over D-Bus, so a failed archive or watchdog unit shows beside
  the supervisor's state. The reading never changes the exit status, which
  stays the supervisor's health.

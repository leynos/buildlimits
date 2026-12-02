# Enforce closed cache-outcome retention independently of XZ archiving

This ExecPlan is a living document. The sections `Progress`,
`Surprises & discoveries`, `Decision log` and `Outcomes & retrospective` must
be kept up to date as work proceeds.

Status: IN PROGRESS (2026-11-27; plan recorded, implementation started).

## Purpose / big picture

Issue #72 requires a timer-friendly maintenance path that enforces the
configured cache-outcome retention policy over closed history without first
compressing sealed segments to XZ. The existing `run` command applies the same
validated policy, but it archives every sealed source before its eviction
phase, so a host that only needs retention enforcement cannot avoid the
compression cost, and an age or byte straddler that is still sealed cannot be
trimmed at all.

The change adds a second operation, `retain`, to
`build-limits-outcome-archive`. It shares the validated `RetentionPolicy`, the
archive lock, the settled snapshot, the planner's ordering, oldest-first
eviction, the retention floor and the documented exit codes. It never schedules
archival. A sealed source that straddles a bound is rewritten in place as
verified plain JSON Lines, protected by a durable marker, so an interrupted
maintenance pass is repaired rather than trusted.

## Constraints

- Reuse the validated retention policy and its age, logical-byte and optional
  record-count bounds. Byte and record eviction follow append order; age expiry
  follows observation time, with cutoff equality retained.
- Enforce the bounds across active and closed history (sealed and archived)
  without requiring new sealed history to be compressed first.
- Keep working memory bounded: every pass streams one row and one chunk.
- Recover safely from interruption and insufficient disk space, and report
  limits, eviction reasons and maintenance failures as bounded diagnostics.
- Archive-mode planning and execution stay bit-for-bit unchanged.

## Progress

- [x] Load repository guidance, retention, archive planning, eviction, segment
      scan, file, state and report modules.
- [x] Rename the branch and open the Lody session record on issue #72.
- [x] EP-1: sealed marker, inventory distrust, in-place trim and repair.
- [x] EP-2: retain mode in the planner, executor, aggregation and settlement.
- [x] EP-3: clock guard, operation-aware state, report and metrics.
- [x] EP-4: `retain` subcommand, operation-aware rendering, users' guide
      procedure with tested service/timer examples, ADR 010 addendum and the
      repository-layout entry.
- [x] EP-5: no-XZ enforcement, accounting, restart, clock, fault, memory and
      documentation-example tests.
- [x] EP-6 (review round 1): CodeRabbit's 17 findings were all valid and are
      fixed. The clock decision is re-evaluated under the lock, a failed
      baseline write preserves the report's state flags and is persisted, an
      unrepresentable baseline number is refused, `narrow` distinguishes proven
      absence from an inspection fault with `is_proven_absent`, a completed
      removal is not an eviction barrier, strict cleanup propagates inspection
      errors, reports say whether a baseline was written, a preview detects a
      jump without claiming withholding, and the guide's output examples are
      marked and exercised.
- [x] EP-6 (review round 2): the five follow-up findings are fixed. The
      guide distinguishes a failed first baseline write from a failed update,
      and marks the preview command rather than the mutating one; the clock
      test configures both bounds so the byte bound is asserted while the age
      bound is withheld; the pending test leaves its path absent so a faulty
      `Path.exists` check would fail it; the single-file duplication exception
      keeps the shape the installed gate emits and accepts.
- [x] EP-6 (review round 3): the byte allowance now excludes a final
      undecodable fragment the reader drops, with a regression test that fails
      without the adjustment; the guide distinguishes a failed first baseline
      write from a failed update.
- [x] EP-6 (review round 4): the guide states that one applicable bound can
      require whole-source removal, and limits the no-compression claim to
      sealed history.
- [x] EP-6 (coverage): the hosted coverage ratchet fell 1.07 points, so the
      branch adds focused tests for the new guards, the baseline failure lines,
      the truncated stream, the corrupt-row trim, real boot-clock sources, the
      unsettled reading and the retention-mode duplicate. Local slipcover line
      coverage is 91.46% against a threshold of 91.31%.
- [x] EP-6 (CodeScene): the local delta's complexity and duplication findings
      were cleared by extracting the cleanup walk, the sealed scan, the shared
      per-entry dispatch, the retention decision maps and the age straddler
      predicate, and by splitting the boot-time guard and the pending filters.
- [x] EP-6 (assessment round 1): CodeRabbit's original-issue assessment found
      a capacity-accounting defect in the guarded follow-up scan and a
      misleading `truncated_xz` reason for a plain-output verification
      failure. Both are fixed, with tests for byte and record bounds under a
      withheld age bound, a restart sealed then trimmed by `retain`, and a
      whole-segment record eviction with the XZ entry points disabled.
- [x] EP-6 (formal review round 3): all six inline findings and the minor
      finding are addressed. The clock baseline read moved to a filesystem
      adapter that names an environmental read failure separately from an
      absent or damaged record; the locked attempt's clock decision is what a
      post-lock fault reports; the sealed rewrite's marker temporary carries
      the maintenance prefix; the byte allowance counts the newline a plain
      rewrite restores; `sealed_metadata_document` documents its parameters and
      the naive-timestamp refusal; the sealed fixture directory is created
      `0700`; the cleanup fault test stubs `unlink` with a mock and asserts the
      scanned name; and a retention deletion publishes a durable
      `segment-NNNNNNNNNNNN.jsonl.removed` marker before unlinking, which the
      gap scan and the next floor derivation read. The developer's guide §4 and
      §9.1 now describe the retain operation, the marker protocols, the clock
      guard and the internal interfaces, and repository-layout and ADR 010
      cross-reference them.
- [x] EP-6 (round 3 published): committed as 6be3b84 and pushed. Every gate
      passes locally: `make check-fmt`, `make lint` (including DF12 pylint,
      Ambrleaks, dead code, duplication and action validation), `make
      typecheck`, `make markdownlint` (including spelling), `make nixie` and
      `make test` (5,095 passed, 89 skipped). The duplication gate needed two
      new module splits (`outcome_archive_allowance`,
      `outcome_store_documents` owning the sealed-metadata builder) and fresh
      allow entries for the enlarged prelude, naming, refusal-stub and
      import-block families; four superseded entries were removed.
- [x] EP-6 (local review): `coderabbit review --agent` found one minor
      data-integrity concern: a removal marker written before an unlink that
      failed could explain a later loss of a sequence the store still held.
      Fixed by withdrawing the marker as the fault propagates
      (`withdraw_if_survived`, keyed on proven absence) and by reconciling, at
      the start of every locked run, any marker whose sequence still has a
      source or an archive (`clear_restored`). Tests cover the failed unlink
      for both the sealed trim and the whole-entry deletion, a crash between
      marker and unlink, and the reconciliation of a surviving source or
      archive. The splits pushed two more modules over the line, so the
      deletion-fault suite moved to
      `tests/test_outcome_archive_delete_faults.py`.
- [x] EP-6 (formal review round 4): the four inline findings and four
      pre-merge rows are addressed. A post-lock fault now reports whether the
      baseline write that followed it succeeded; a failed marker withdrawal
      writes a `*.removed.cancelled` record so the leftover marker is inert,
      and a failure of both routes propagates as a maintenance fault;
      `settled_snapshot` moved to `outcome_segment_inventory`;
      `composed_trim` takes an open `LineStream` and the allowance module is
      free of filesystem imports; the guide corrects the clock example, the
      baseline-failure wording, the `retention_run` event, `last-retain.json`
      and the `outcome_store_clock` row. Tests cover the cancellation route,
      the double-failure fault, the in-memory allowance, and the
      baseline-write result. The settlement suite was split so every file stays
      under the 400-line bound.
- [x] EP-6 (formal review round 5): the two inline findings and three
      pre-merge rows are addressed. Cleanup now selects records by name so a
      cancellation record below the floor is retired with its marker, and a
      cleanup failure is reported as `marker_cleanup_failed` with
      `Maintenance.markers_cleared` in the JSON and plain report. The floor is
      installed before cleanup and the report is written afterwards, so the
      persisted document describes the result. `_held_state` distinguishes
      held, absent and unknown, and an uninspectable sequence raises rather
      than reading as absent. Property tests cover the floor with durable
      removals, the composed byte allowance (including torn tails), `narrow`
      and the failed-eviction barrier, and retain transitions over generated
      lifecycles. The developer's guide and ADR 010 document the cancellation
      record.
- [x] EP-6 (formal review round 6): the five inline findings and four
      pre-merge rows are addressed. The floor's durability now gates record
      retirement, the plain report prints a cleanup fault independently of the
      other maintenance branches, and the withdrawal wording states the window
      in which a leftover marker can still excuse a loss. Boot-clock sources
      carry an explicit `recorded`/`unavailable`/`unreadable` state through the
      reading, report, codec and renderer. The persistence step moved to
      `outcome_archive_persist`, `write_report` was kept as the state writer's
      name, and the guide's module ownership was corrected. The migration
      guide documents `retain`, the new fields, `retention_run`,
      `last-retain.json`, the clock guard and the retain timer step. Property
      tests now cover all three final-row states, assert every eligible
      narrow step survives, and cover a removal recorded after a cancellation.
- [x] EP-6 (main advanced): main moved to 597111d, so the branch was merged
      with it (fec69c7) and the three conflicting documents were reconciled by
      hand: the module tables keep both branches' rows, and the migration
      table keeps main's drain-release row beside the retain subcommand.
- [x] EP-6 (formal review round 7): the five inline findings and four
      pre-merge rows are addressed. A recorded baseline that lacks a boot field
      reports `clock_comparison: not_comparable`, distinct from a fresh store's
      `no_baseline` and from a completed comparison. A floor that is not
      durable marks `markers_cleared` false and the plain report warns. State
      and baseline write faults print independently. The clock decision is a
      `ClockDecision` value inside `ArchiveContext`. `_prepare` split into
      `_prepare_store` and `_remove_abandoned_maintenance`. Persistence and its
      classification are separate pure and effectful halves, and the operation
      branches were confined to properties and lookup tables. The retain row,
      the migration timer step, the users' guide records/diagnostics/reasons
      and the repository-layout entry were updated, and an inspection
      read-only regression test was added.
- [x] EP-6 (formal review round 8): the seven inline findings and two
      pre-merge rows are addressed. `ArchiveContext` documents one
      `clock_decision`; a failed baseline write keeps an unsettled
      classification; `clock_comparison` has a `no_baseline` state and treats a
      reboot as not comparable; `last-run.json` and `last-retain.json` are
      described as the latest persisted reports; the users' guide explains a
      marker left by an interruption and the marker kept when the floor write
      fails. The five `tool.duplication_gate.unit` tables became `allow`
      entries, the inspection test pins its clock, and the migration timer
      guidance no longer orders the timers. `retain` is split into a read
      value, a pure narrowing step and pass control; `_measure` is separate
      from `_build_report`; the baseline write is an explicit step outside the
      fault handler; and the sealed trim's marker/rename/metadata/removal
      sequence lives in one publish function, with metadata helpers in
      `outcome_sealed_metadata`. The archive fault tests still inject faults at
      the documented module seams; replacing those seams with injected ports is
      proposed as a follow-up rather than folded into this retention change.
- [x] EP-6 (main advanced again): main moved to c40dea4, merged as 37d932b;
      the guide and `pyproject.toml` conflicts were resolved by keeping both
      branches' rows and allow entries.
- [x] EP-6 (formal review round 9): the three inline findings and two
      pre-merge rows are addressed. An untrustworthy seal time records the
      rewrite moment (documented and tested for absent, numeric and null
      metadata). A partial removal's leftover metadata and marker are retried
      by the next maintenance pass. An oversized clock baseline is classified
      as damaged rather than unreadable, with state and firing tests. The
      ENOSPC test now retries and asserts the trim, the memory bounds carry
      their measured peaks, and the guide names `outcome_sealed_metadata` and
      its use by the file and trim modules.
- [x] EP-6 (formal review round 10): the four remaining findings are
      addressed. Removal recovery is now atomic: removing a sequence renames
      its own file to `segment-NNNNNNNNNNNN.jsonl.removed`, so a failed rename
      publishes nothing and no withdrawal step can leave a trusted record
      behind. The cancelled-record route and its helpers were removed,
      reconciliation refuses a record beside a live sequence, and fault and
      restart tests cover a failed rename followed by loss and a later
      completed removal. `archive_run` and `retention_run` publish
      `maintenance_state_written`, `maintenance_baseline_written` and
      `maintenance_markers_cleared` beside the primary reason, with combined
      failure tests, a schema entry and an updated query snapshot. The
      annotation-introspection and baseline-write docstrings were corrected,
      and the removal-record documentation, ADR 010 and the migration guide
      describe the atomic protocol. The generated lifecycle properties carry a
      per-test 120-second timeout because they exceed the global 30-second
      limit under xdist load.
- [x] EP-6 (local review, round 11): `coderabbit review --agent` found 19
      findings, all addressed. A compressed byte-only trim skips its
      measurement pass; `run_retain`, `sealed_at_of` and `scan_sealed` gained
      parameter sections; `write_report` matches on the operation instead of
      using `getattr`; `sequence_set` is public; a cleanup fault keeps an
      unsettled, no-headroom or corrupt classification; the removal-record
      sync failure is documented and pinned; the allowance property asserts
      the longest kept suffix; the busy-lock test reports a skewed pre-lock
      decision; the clock fixtures moved to `outcome_clock_helpers`; the
      duplicate truncation test was removed and the unterminated test now
      writes the unterminated source; two shadowing test helpers were renamed
      or reused; the missing-source case is parametrized; a guard test name
      matches its assertions; and the users' guide gap-recovery wording
      agrees with the record protocol.
- [x] EP-6 (formal review round 12): the cross-filesystem finding is
      addressed. Removing a sealed source publishes its record by renaming the
      source into the archive directory, so
      `outcome_archive_lock.require_same_device` now refuses a store whose
      sealed and archive directories sit on different devices before any work.
      Unit tests cover same-device and split-device layouts, a run-level test
      pins the refusal, and the users' guide, developers' guide and ADR 010
      state the one-filesystem requirement. The guard lives in
      `outcome_archive_lock`, which already owns the run preconditions, so
      `outcome_archive_dirs` stays under the module-size limit.
- [ ] EP-6 (remaining): hosted CI green, CodeRabbit confirmation, readiness,
      merge.

Gate evidence at this point: `make check-fmt`, `make lint` (including DF12
pylint, Ambrleaks, dead code, duplication and action validation),
`make typecheck`, `make markdownlint` (including spelling), `make nixie` and
`make test` (5,309 passed, 89 skipped) all succeed.

## Surprises & discoveries

- `outcome_archive_retain.retain` is the post-plan retention aggregation, not a
  command. The new `retain` operation shares its bounded follow-up passes.
- Sealed metadata is written by the writer with `schema`, `sequence`,
  `salt_id`, `record_count`, both observation bounds and `sealed_at`; a rewrite
  must preserve the seal time.
- `outcome_store_sealing.highest_segment_name` parses any name beginning with
  `segment-` and yields the same sequence for a marker, so markers cannot push
  the writer's counter; maintenance temporaries start with `.` and are ignored.

## Decision log

- Record decision: add a `retain` operation to the existing command rather than
  a second executable, so the policy, lock, floor and exit codes cannot drift.
- Record decision: trim a sealed straddler in place with a durable
  `segment-<sequence>.jsonl.trimming` marker and a `retain-` temporary prefix;
  the inventory distrusts a marked source's metadata, and repair re-derives it
  from the file.
- Record decision: keep existing archives as archives (recompress or delete
  whole); never convert an archive back to plain.
- Record decision: a persisted `clock-baseline.json` (boot identifier, wall
  time, boot time) withholds age eviction for one locked run after a jump of
  more than one day; capacity bounds still apply. `inspect` and `--dry-run`
  report the decision without applying it or writing a baseline.
- Record decision: the module grew past the 400-line bound, so planning and
  execution under the lock (`outcome_archive_execute`), the clock decision and
  baseline (`outcome_archive_firing`), pending-work bookkeeping
  (`outcome_archive_pending`), duplicate reconciliation
  (`outcome_archive_reconcile`), retention decisions
  (`outcome_archive_retention_plan`) and the plain renderer
  (`outcome_archive_render`) each have their own module. `outcome_archive`
  keeps the entry points and fault mapping.
- Record decision: `TrimWalk` in `outcome_archive_trim` owns the row-decision
  counters, so the archive writer and the plain writer cannot disagree about
  which rows a policy drops.
- Record decision: publish a removal record by renaming the removed segment's
  own file, so the deletion and its evidence are one atomic step. A failed
  rename leaves the segment in place and publishes nothing, which removes the
  window in which a failed withdrawal could leave a trusted marker beside a
  live sequence. The earlier marker-plus-cancellation protocol and its
  withdrawal helpers were removed; revision 2 of ADR 010 D49 records the
  amendment.

## Verification plan

- `tests/test_outcome_retention_sealed.py`: no-XZ enforcement for age, byte and
  record bounds, partial and whole eviction, mixed active and closed
  accounting, existing archives, restart, reduced bounds and clock movement.
- `tests/test_outcome_sealed_trim_faults.py`: `ENOSPC`, verification failure,
  interruption after each publication step, failed deletion barriers.
- Extended CLI, report-line and metrics tests for `retain`, `operation`,
  `clock_skew`, exit codes, `last-retain.json` and the `retention_run` event.
- Memory scaling across 4,000 and 16,000 rows using the existing trace
  thresholds.
- `make check-fmt`, `make lint`, `make typecheck`, `make test`,
  `make markdownlint`, `make nixie`, `make all`.

## Outcomes & retrospective

Pending.

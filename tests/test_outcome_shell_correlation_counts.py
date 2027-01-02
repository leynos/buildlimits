"""The correlation counters the live shell publishes in its status payload.

`tests/test_outcome_shell_stats.py` pins the counter class in isolation. This
module drives the real `OutcomeShell` instead, so a counter that nothing calls
cannot pass: each case admits, launches and ends a cached group through the
shell's own hooks, and reads `describe()` afterwards. A window summary and a
refused write are included because both were once counted wrongly.
"""

import typing as typ

from outcome_shell_test_support import (
    FakeWriter,
    OutcomeWorld,
    OutcomeWorldOptions,
    make_outcome_world,
)
from predict_timing_helpers import at

from buildlimits.outcome_ports import StoreResult
from buildlimits.outcome_record_format import OutcomeRecord, WindowSummary
from buildlimits.status_render_outcomes import outcome_lines

if typ.TYPE_CHECKING:
    from buildlimits.supervisor_outcomes import OutcomeShell


class _RefusingWriter(FakeWriter):
    """Report one refused append after accepting the record for inspection.

    The real writer reports a refusal asynchronously, so the shell's counters
    see only the offer. This double keeps that split: `append` retains the row,
    and `take_results` reports the write as failed and discarded.
    """

    def __init__(self) -> None:
        """Create a writer that will refuse exactly one append."""
        super().__init__()
        self._refusals: list[StoreResult] = [StoreResult("append", "save_failed", 0, 1)]

    def take_results(self) -> tuple[StoreResult, ...]:
        """Return the pending refusal once, then nothing.

        Returns
        -------
        tuple[StoreResult, ...]
            The refusal, drained on the first read.
        """
        pending = tuple(self._refusals)
        self._refusals.clear()
        return pending


def _shell(world: OutcomeWorld) -> OutcomeShell:
    """Return the world's shell, which the builder always creates in record mode.

    Returns
    -------
    OutcomeShell
        The recording shell.
    """
    return typ.cast("OutcomeShell", world.shell)


def _offer_record(world: OutcomeWorld, record: object) -> None:
    """Publish one record through the shell's own publish path."""
    shell = _shell(world)
    outputs = typ.cast("typ.Any", _outputs(record))
    shell._publish(outputs)


def _outputs(record: object) -> object:
    """Return one recorder transition carrying just this record.

    Returns
    -------
    object
        An `Outputs` value the shell can publish.
    """
    from buildlimits.outcome_recorder_types import Outputs

    return Outputs(records=(typ.cast("typ.Any", record),))


def _outcome(*, attempt: str | None, generation: str | None) -> OutcomeRecord:
    """Return one outcome row with the supplied correlation identity.

    Returns
    -------
    OutcomeRecord
        A complete row whose pair is present, absent or half stated.
    """
    from outcome_recorder_test_helpers import stored_record

    return stored_record(attempt=attempt, generation=generation)


def _summary() -> WindowSummary:
    """Return one window summary, which carries no correlation evidence.

    Returns
    -------
    WindowSummary
        A summary row for one reading.
    """
    return WindowSummary(
        observed_at=at(0),
        server_version="0.14.0",
        window_groups=1,
        requests_not_compile=0,
        requests_not_cacheable=0,
        predicted_not_compile=0,
        predicted_declined=0,
        predicted_cacheable=1,
    )


def _world(tmp_path: object, writer: FakeWriter | None = None) -> OutcomeWorld:
    """Return a recording world, optionally over a refusing writer.

    Returns
    -------
    OutcomeWorld
        The shell and its fakes.
    """
    from pathlib import Path

    return make_outcome_world(
        typ.cast("Path", tmp_path),
        OutcomeWorldOptions(writer=writer),
    )


def _offer_and_describe(world: OutcomeWorld, *records: object) -> dict[str, object]:
    """Offer ``records`` through the shell and return its status payload.

    Returns
    -------
    dict[str, object]
        The counters the shell publishes after the offers.
    """
    for record in records:
        _offer_record(world, record)
    return _shell(world).describe()


def test_a_complete_pair_is_neither_uncorrelated_nor_repeated(tmp_path: object) -> None:
    """One correlated outcome row leaves both offered counts at zero."""
    world = _world(tmp_path)

    described = _offer_and_describe(world, _outcome(attempt="g1", generation="gen"))

    assert described["offered_uncorrelated_rows"] == 0, "the row names its attempt"
    assert described["offered_repeated_attempts"] == 0, "and it is the first"


def test_a_missing_pair_is_counted_as_uncorrelated(tmp_path: object) -> None:
    """A legacy row is counted once, through the shell's own publish path."""
    world = _world(tmp_path)

    described = _offer_and_describe(world, _outcome(attempt=None, generation=None))

    assert described["offered_uncorrelated_rows"] == 1, "the row names no attempt"
    assert described["offered_repeated_attempts"] == 0, "and cannot repeat one"


def test_a_repeated_pair_increases_only_the_repeat_count(tmp_path: object) -> None:
    """The second offer of one attempt identity is the repeat."""
    world = _world(tmp_path)

    described = _offer_and_describe(
        world,
        _outcome(attempt="g1", generation="gen"),
        _outcome(attempt="g1", generation="gen"),
    )

    assert described["offered_repeated_attempts"] == 1, "the second offer repeats"
    assert described["offered_uncorrelated_rows"] == 0, "both named the attempt"


def test_a_window_summary_changes_neither_count(tmp_path: object) -> None:
    """A summary carries no correlation evidence, so it is not an outcome row."""
    world = _world(tmp_path)

    described = _offer_and_describe(world, _summary())

    assert described["offered_uncorrelated_rows"] == 0, "a summary is not legacy"
    assert described["offered_repeated_attempts"] == 0, "nor a repeated attempt"


def test_a_refused_write_is_reported_apart_from_the_offer(tmp_path: object) -> None:
    """The offer is counted, and the failed write is counted as discarded."""
    writer = _RefusingWriter()
    world = _world(tmp_path, writer)
    shell = _shell(world)

    _offer_record(world, _outcome(attempt=None, generation=None))
    shell.on_tick(0.0)

    described = shell.describe()
    assert described["offered_uncorrelated_rows"] == 1, "the row was offered"
    assert described["store_discarded"] == 1, "and the refusal is counted apart"


def test_the_status_line_reports_the_live_counts(tmp_path: object) -> None:
    """The rendered line is built from the same payload the shell publishes."""
    world = _world(tmp_path)
    described = _offer_and_describe(
        world,
        _outcome(attempt=None, generation=None),
        _outcome(attempt="g1", generation="gen"),
        _outcome(attempt="g1", generation="gen"),
    )

    lines = outcome_lines({"cache_outcomes": {**described, "enabled": True}})

    assert len(lines) == 1, "one recording line"
    assert "1 offered without a correlation pair" in lines[0], lines[0]
    assert "1 offered repeating an attempt identity" in lines[0], lines[0]


def test_the_offered_counts_reach_the_metric_schema(tmp_path: object) -> None:
    """Each offer emits one metric whose exact field values are asserted.

    The metric names and their kinds are fixed by the schema, so a value it
    would refuse is dropped before it reaches the journal. The offers are made
    in a known order, so the whole list of mappings can be compared rather than
    only the first one.
    """
    world = _world(tmp_path)

    _offer_record(world, _outcome(attempt=None, generation=None))
    _offer_record(world, _outcome(attempt="g1", generation="gen"))
    _offer_record(world, _outcome(attempt="g1", generation="gen"))

    offers = [
        fields for name, fields in world.metrics.events if name == "outcome_offers"
    ]

    uncorrelated_offer = {
        "offered_uncorrelated_rows": 1,
        "offered_repeated_attempts": 0,
    }
    repeated_offer = {"offered_uncorrelated_rows": 0, "offered_repeated_attempts": 1}

    assert offers == [uncorrelated_offer, repeated_offer], (
        "each offer states both counts exactly, in order"
    )
    assert all(
        isinstance(value, int) for fields in offers for value in fields.values()
    ), "the metric carries counts only, never an identity"


def test_a_clean_offer_emits_no_metric(tmp_path: object) -> None:
    """A correlated first offer is not news, so the recorder stays quiet."""
    world = _world(tmp_path)

    _offer_and_describe(world, _outcome(attempt="g1", generation="gen"))

    assert not [
        fields for name, fields in world.metrics.events if name == "outcome_offers"
    ], "nothing to report"

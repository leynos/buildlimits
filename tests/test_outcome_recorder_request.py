"""Per-request labels need no window, baseline or quiet point (ADR 014 D5)."""

import dataclasses as dc
import datetime as dt
import typing as typ

import outcome_recorder_test_helpers as helpers

from buildlimits.outcome_record_format import OutcomeRecord
from buildlimits.outcome_recorder_types import Ended, Launched
from buildlimits.outcome_request_label import RequestEvidence

if typ.TYPE_CHECKING:
    from types import ModuleType

    from buildlimits import outcome_recorder_types, outcome_request_label

ADMITTED_AT = dt.datetime(2026, 10, 24, 11, 59, tzinfo=dt.UTC)
ENDED_AT = dt.datetime(2026, 10, 24, 12, 5, tzinfo=dt.UTC)


def _evidence(exit_: str = "ok", marker: str = "probes_only") -> RequestEvidence:
    """Build one request's verified evidence."""
    return RequestEvidence(
        exit=typ.cast("outcome_request_label.ExitEvidence", exit_),
        marker=typ.cast("outcome_request_label.MarkerEvidence", marker),
    )


def _launch(
    recorder: ModuleType,
    group_id: str,
    now: float,
    *,
    is_request: bool = True,
) -> Launched:
    """Build a cached launch, request-labelled unless the test says otherwise."""
    payload = typ.cast(
        "outcome_recorder_types.LaunchPayload",
        helpers.launch_payload(recorder, helpers.cache_key()),
    )
    payload = dc.replace(payload, is_request_labelled=is_request)
    return Launched(
        group_id=group_id,
        is_cached=True,
        payload=payload,
        now=now,
        admitted_at=ADMITTED_AT,
    )


def _ended(
    recorder: ModuleType,
    group_id: str,
    now: float,
    evidence: RequestEvidence | None,
) -> Ended:
    """Build the end of one group, carrying the shell's evidence."""
    return Ended(
        group_id=group_id,
        is_clean=True,
        now=now,
        observed_at=ENDED_AT,
        evidence=evidence,
    )


def _advance(
    recorder: ModuleType, state: outcome_recorder_types.RecorderState, *events: object
) -> tuple[outcome_recorder_types.RecorderState, list[outcome_recorder_types.Outputs]]:
    """Apply events in order, returning the state and every output."""
    outputs = []
    for event in events:
        state, output = recorder.advance(state, event)
        outputs.append(output)
    return state, outputs


def test_four_concurrent_groups_are_labelled_with_no_quiet_point() -> None:
    """Cold and warm compiles of known crates are labelled while nothing is quiet.

    Six groups are admitted before any ends, so the host is never idle. Each
    ends with its own evidence, in an order unrelated to the launch order, and
    gets its own label.
    """
    recorder = helpers.outcome_module("outcome_recorder")
    expected = {
        "g1": ("hit", _evidence(marker="probes_only")),
        "g2": ("miss", _evidence(marker="server_compile")),
        "g3": ("hit", _evidence(marker="probes_only")),
        "g4": ("miss", _evidence(marker="server_compile")),
        "g5": ("hit", _evidence(marker="probes_only")),
        "g6": ("miss", _evidence(marker="server_compile")),
    }
    state = recorder.Idle()
    for index, group_id in enumerate(expected):
        state, _ = _advance(recorder, state, _launch(recorder, group_id, 1.0 + index))
    labelled: dict[str, tuple[str, str, str, int]] = {}

    for index, group_id in enumerate(("g4", "g1", "g6", "g3", "g2", "g5")):
        _name, evidence = expected[group_id]
        state, (output,) = _advance(
            recorder, state, _ended(recorder, group_id, 10.0 + index, evidence)
        )
        (event,) = output.events
        labelled[group_id] = (
            event.cache_result,
            event.outcome_attribution,
            event.outcome_reason,
            event.window_groups,
        )
        assert output.commands == (), "a label needs no statistics query"

    assert {name: value[0] for name, value in labelled.items()} == {
        name: pair[0] for name, pair in expected.items()
    }, "every group got its own label"
    assert {value[1:] for value in labelled.values()} == {("request", "none", 1)}, (
        "each is a one-request label with the request attribution"
    )
    assert recorder_progress_window(state) == (), "no launch ever entered the window"


def recorder_progress_window(
    state: outcome_recorder_types.RecorderState,
) -> tuple[object, ...]:
    """Return the window entries of a recorder state."""
    return typ.cast("tuple[object, ...]", state.progress.window.entries)


def test_request_launches_never_overflow_the_window() -> None:
    """A hundred in-flight request launches produce no ``window_overflow``."""
    recorder = helpers.outcome_module("outcome_recorder")
    state = recorder.Idle()
    outputs: list = []

    for index in range(100):
        state, step = _advance(recorder, state, _launch(recorder, f"g{index}", index))
        outputs.extend(step)

    assert all(output.events == () for output in outputs), "nothing was refused"
    assert len(state.progress.active) == 100, "all hundred are tracked until they end"


def _ending(
    recorder: ModuleType, evidence: RequestEvidence | None, *, has_key: bool = True
) -> outcome_recorder_types.Outputs:
    """Launch one request group, end it with ``evidence`` and return the output."""
    launch = _launch(recorder, "g1", 1.0)
    if not has_key:
        launch = dc.replace(launch, payload=dc.replace(launch.payload, key=None))
    state, _ = _advance(recorder, recorder.Idle(), launch)
    _state, (output,) = _advance(recorder, state, _ended(recorder, "g1", 2.0, evidence))
    return output


def _baseline(recorder: ModuleType) -> outcome_recorder_types.RecorderState:
    """Return a recorder state that already holds a statistics baseline."""
    return typ.cast(
        "outcome_recorder_types.RecorderState", helpers.baseline_state(recorder)
    )


def _after(
    recorder: ModuleType, *events: object
) -> outcome_recorder_types.RecorderState:
    """Launch request group ``g1`` at 1.0, apply ``events`` and return the state."""
    state, _ = _advance(
        recorder, recorder.Idle(), _launch(recorder, "g1", 1.0), *events
    )
    return state


def test_a_label_row_carries_the_admission_and_the_end_moment() -> None:
    """The row is dated when the group ended and the marker was read."""
    output = _ending(helpers.outcome_module("outcome_recorder"), _evidence())

    (record,) = output.records
    assert isinstance(record, OutcomeRecord), record
    assert record.outcome == "hit", "probes alone are a hit"
    assert record.outcome_attribution == "request", "the new attribution is stored"
    assert record.admitted_at == ADMITTED_AT, "the admission moment is kept"
    assert record.observed_at == ENDED_AT, "the label is dated at the marker read"
    assert record.label_time_provenance == "verified", "that moment is proven"
    assert record.generation_digest is None, "no counter window produced it"


def test_a_missing_marker_stays_unknown_with_its_closed_reason() -> None:
    """Silence is never a hit."""
    recorder = helpers.outcome_module("outcome_recorder")

    (event,) = _ending(recorder, _evidence(marker="unreported")).events

    assert (event.cache_result, event.outcome_reason, event.outcome_attribution) == (
        "unattributed",
        "shim_unreported",
        "none",
    ), "no label was guessed and no attribution is claimed"


def test_an_end_without_evidence_is_never_dropped_or_guessed() -> None:
    """A request-labelled launch whose shell supplied no evidence is unreported."""
    (event,) = _ending(helpers.outcome_module("outcome_recorder"), None).events

    assert (event.cache_result, event.outcome_reason) == (
        "unattributed",
        "shim_unreported",
    ), "an outcome is published for every request"


def test_a_failed_request_is_labelled_failed_whatever_the_marker_says() -> None:
    """A compile error is its own result, never a hit or a miss."""
    recorder = helpers.outcome_module("outcome_recorder")

    (event,) = _ending(
        recorder, _evidence(exit_="failed", marker="server_compile")
    ).events

    assert event.cache_result == "failed", "a failure is not a miss"


def test_a_request_without_a_key_publishes_but_stores_nothing() -> None:
    """The omission is counted by cause, as for a window label."""
    output = _ending(
        helpers.outcome_module("outcome_recorder"), _evidence(), has_key=False
    )

    assert output.records == (), "there is no key to store a row under"
    assert output.events[0].record_omitted == "key_unavailable", "and it says why"


def test_ending_a_request_launch_invalidates_the_baseline() -> None:
    """The launch moved sccache's counters, so the old baseline no longer holds."""
    recorder = helpers.outcome_module("outcome_recorder")
    state = _baseline(recorder)
    state, _ = _advance(recorder, state, _launch(recorder, "g1", 1.0))

    state, _ = _advance(recorder, state, _ended(recorder, "g1", 2.0, _evidence()))

    assert state.progress.baseline is None, "a later window cannot reuse it"


def test_a_request_host_takes_no_speculative_baseline() -> None:
    """With no windowed launch there is nothing a baseline could serve."""
    recorder = helpers.outcome_module("outcome_recorder")
    state = _after(recorder, _ended(recorder, "g1", 2.0, _evidence()))

    state, (output,) = _advance(
        recorder, state, helpers.clear_gate_event(recorder, 3.0)
    )

    assert output.commands == (), "no statistics query is started for nothing"


def test_a_window_launch_alongside_request_launches_still_uses_the_window() -> None:
    """The counter window remains the fallback for a launch that has no shim."""
    recorder = helpers.outcome_module("outcome_recorder")
    state, _ = _advance(
        recorder,
        _baseline(recorder),
        _launch(recorder, "request", 1.0),
        _launch(recorder, "fallback", 1.1, is_request=False),
    )

    assert [entry.group_id for entry in state.progress.window.entries] == [
        "fallback"
    ], "only the launch without evidence is windowed"


def test_a_window_fallback_still_starts_its_query_when_quiet() -> None:
    """The fallback path keeps its baseline reading after a request launch ended."""
    recorder = helpers.outcome_module("outcome_recorder")
    state, _ = _advance(
        recorder,
        recorder.Idle(),
        _launch(recorder, "request", 1.0),
        _ended(recorder, "request", 2.0, _evidence()),
        _launch(recorder, "fallback", 3.0, is_request=False),
    )

    _state, begun = helpers.begin_query(
        state, recorder, helpers.clear_gate_event(recorder, 4.0)
    )

    assert any(isinstance(item, recorder.StartQuery) for item in begun.commands), (
        "a window launch with no baseline is read when quiet"
    )


def test_a_graceful_stop_accounts_for_a_running_request_launch() -> None:
    """No admitted request disappears from the outcome counts."""
    recorder = helpers.outcome_module("outcome_recorder")
    state = _after(recorder)

    _state, (output,) = _advance(
        recorder, state, recorder.Stopping(now=5.0, observed_at=helpers.OBSERVED_AT)
    )

    (event,) = output.events
    assert (event.cache_result, event.outcome_reason) == (
        "unattributed",
        "supervisor_stopped",
    ), "the stop reason is the existing closed one"


def test_a_group_ending_twice_is_labelled_once() -> None:
    """A repeated end event cannot publish a second outcome."""
    recorder = helpers.outcome_module("outcome_recorder")
    state = _after(recorder, _ended(recorder, "g1", 2.0, _evidence()))

    _state, (output,) = _advance(
        recorder, state, _ended(recorder, "g1", 3.0, _evidence())
    )

    assert output.events == (), "the second end is ignored"

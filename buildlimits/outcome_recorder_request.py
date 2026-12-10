"""Label a request from its own evidence, without a counter window (ADR 014 D5).

A launch composed through the compiler shim is kept out of the window. It needs
no baseline, quiet point or reading: when its group ends, the shell hands the
reducer the verified exit and shim report, and the label follows from them.
The launches still moved sccache's counters, so ending one invalidates any
baseline, as an overflow does; a later window then re-baselines rather than
counting requests it never held.
"""

import dataclasses as dc

from buildlimits.outcome_recorder_effects import _with_progress
from buildlimits.outcome_recorder_outputs import (
    _EventDetails,
    _pair_events_and_records,
)
from buildlimits.outcome_recorder_types import (
    Ended,
    Launched,
    Outputs,
    RecorderState,
    _Launch,
)
from buildlimits.outcome_request_label import UNREPORTED, label_request
from buildlimits.outcome_sightings import ChildSightings


def new_launch(event: Launched) -> _Launch:
    """Start tracking one cached launch from its admission event.

    Returns
    -------
    _Launch
        The launch, with sightings sized to the metadata it carries.
    """
    return _Launch(
        event.group_id,
        event.payload,
        event.now,
        sightings=ChildSightings(has_metadata=event.payload.metadata is not None),
        admitted_at=event.admitted_at,
    )


def retain_request_launch(state: RecorderState, event: Launched) -> RecorderState:
    """Track a request-labelled launch outside the counter window.

    Returns
    -------
    RecorderState
        The state with the launch active, never windowed, and any statistics
        reading in flight marked as straddled.
    """
    launch = new_launch(event)
    progress = dc.replace(
        state.progress,
        active=(*state.progress.active, launch),
        has_request_launches=True,
    )
    return _with_progress(state, progress, straddled=True)


def end_request_launch(
    state: RecorderState, launch: _Launch, event: Ended
) -> tuple[RecorderState, Outputs]:
    """Label one ended request-labelled launch and stop tracking it.

    Returns
    -------
    tuple[RecorderState, Outputs]
        The state without the launch and without a baseline, and the event
        and row built from the launch's own evidence.
    """
    ended = dc.replace(
        launch,
        runtime_seconds=max(0.0, event.now - launch.started_at),
        is_clean=event.is_clean,
        completed_at=event.observed_at,
    )
    label = (
        UNREPORTED
        if event.evidence is None
        else label_request(launch.payload.parser_class, event.evidence)
    )
    details = _EventDetails(
        label.cache_result, label.attribution, label.reason, 1, event.now
    )
    outputs = _pair_events_and_records(
        (ended,), lambda _launch: details, event.observed_at
    )
    progress = dc.replace(
        state.progress,
        active=tuple(
            item for item in state.progress.active if item.group_id != launch.group_id
        ),
        baseline=None,
    )
    return _with_progress(state, progress), outputs

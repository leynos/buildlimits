"""Verify queue and admission ordering at the adapter reply boundary.

These tests exercise the real admission loop with scripted supervisor replies.
The renderer sees immutable observations before the schedule changes phase.
"""

import math
import typing as typ
from unittest import mock

from buildlimits import adapter
from buildlimits.adapter_invocation import AdmissionAttempt
from buildlimits.adapter_metrics import AdapterMetrics
from buildlimits.adapter_observation import AdmissionProgress, ProgressPresenter
from buildlimits.protocol import Admitted, Exit, Finished, Queued

if typ.TYPE_CHECKING:
    import pytest

    from buildlimits.adapter_progress import ProgressEvent


def test_queued_presentation_precedes_admitted_phase_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The queued callback cannot reset the phase before admission is observed."""
    now = 0.0
    seen = []
    order = []

    def render(event: ProgressEvent) -> None:
        """Inspect the schedule at the presentation boundary without output."""
        seen.append((event, beat.schedule.running, beat.schedule.phase_started))
        if event.stage == "admitted":
            order.append("notice")

    beat = AdmissionProgress(
        "probe", 100.0, lambda: now, presenter=ProgressPresenter(renderer=render)
    )
    summary = mock.create_autospec(AdapterMetrics, instance=True)

    def mark_attempt(_attempt: AdmissionAttempt) -> None:
        """Record authoritative admission before its human-readable notice."""
        order.append("attempt")

    monkeypatch.setattr(AdmissionAttempt, "admitted", mark_attempt)
    summary.admission.side_effect = lambda _stamp: order.append("metric")
    attempt = AdmissionAttempt(100.0, summary)
    responses = iter((
        (3.0, Queued(4)),
        (7.0, Admitted("g1", False, "admitted")),
        (9.0, Finished(Exit(code=0))),
    ))

    def receive(*_args: object, **_kwargs: object) -> object:
        """Advance observation time independently from presentation."""
        nonlocal now
        now, reply = next(responses)
        return reply

    monkeypatch.setattr(adapter, "_reply_or_restart", receive)
    result = adapter._await_result(mock.Mock(), beat, attempt)
    queued, admitted = seen
    assert queued[0].stage == "queued" and queued[0].ahead == 4, "queue fact retained"
    assert queued[1:] == (False, 0.0), "queued presentation preserves waiting epoch"
    assert admitted[0].stage == "admitted" and admitted[0].seconds == 7, (
        "admitted notice includes waiting time"
    )
    assert admitted[1:] == (False, 0.0), "notice precedes the phase reset"
    assert beat.schedule.running and math.isclose(beat.schedule.phase_started, 7.0), (
        "admission starts active time"
    )
    summary.admission.assert_called_once_with(7.0)
    assert order == ["attempt", "notice", "metric"], "adapter owns admission order"
    assert result.code == 0, "the compiler result survives presentation"


def test_loss_view_tracks_the_invocation_writer() -> None:
    """Metrics consume the same loss snapshot without traversing composition."""
    beat = AdmissionProgress("probe", 1.0)
    read_losses = beat.loss_view()
    assert read_losses().dropped == 0, "new invocation has no losses"
    beat.report_queue(3)
    beat.presenter.writer.report("no stream")
    assert read_losses().dropped >= 1, "the reader observes later losses"

"""Present admission observations without coupling scheduling to stderr.

One AdmissionProgress retains the supervisor position and retry notices for
the logical invocation. The adapter passes its writer here and supplies the
same clock to the scheduler and the retry loop.
"""

import functools
import time
import typing as typ

from buildlimits.adapter_progress import ProgressEvent, render
from buildlimits.adapter_retry import RetryPacing
from buildlimits.heartbeat import Heartbeat
from buildlimits.heartbeat_writer import Delivery, ProgressWriter

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.adapter_invocation import AdmissionAttempt
    from buildlimits.adapter_metrics import ProgressLoss
    from buildlimits.adapter_progress import Stage


_DEDUPLICATED_NOTICE_STAGES = frozenset({"busy", "restarting"})


class ProgressPresenter:
    """Render observations and deduplicate accepted refusal notices.

    Busy and restarting notices remain retryable after a rejected writer offer.
    The presenter remembers either stage only after the writer accepts it.
    Deduplication belongs here because acceptance is a delivery result, not an
    admission fact. Keeping that small policy here avoids exposing writer
    outcomes to the scheduling state.
    """

    def __init__(
        self,
        writer: ProgressWriter | None = None,
        renderer: cabc.Callable[[ProgressEvent], str | None] = render,
    ) -> None:
        """Bind one invocation's diagnostic writer."""
        self.writer = writer if writer is not None else ProgressWriter(None)
        self.renderer = renderer
        self.announced: set[Stage] = set()

    def present(self, event: ProgressEvent, *, notice: bool = False) -> None:
        """Deliver a pulse or one-time transition without changing the schedule."""
        line = self.renderer(event)
        if line is None:
            return
        if event.stage in _DEDUPLICATED_NOTICE_STAGES and event.stage in self.announced:
            return
        result = self.writer.report(line, notice=notice)
        if result is Delivery.ACCEPTED and event.stage in _DEDUPLICATED_NOTICE_STAGES:
            self.announced.add(event.stage)


class AdmissionProgress:
    """Bind admission facts and a notice policy to one invocation."""

    def __init__(
        self,
        label: str,
        interval: float,
        clock: cabc.Callable[[], float] = time.monotonic,
        *,
        presenter: ProgressPresenter | None = None,
    ) -> None:
        """Begin the waiting phase without assuming a queue position."""
        self.schedule = Heartbeat(label, interval, clock)
        self.presenter = presenter if presenter is not None else ProgressPresenter()

    def loss_view(self) -> ProgressLoss:
        """Return the invocation writer through its read-only loss contract.

        Returns
        -------
        ProgressLoss
            The summary source used by adapter metrics.
        """
        writer = self.presenter.writer
        return lambda: writer.loss_summary

    def report_queue(self, update: int | typ.Literal["busy", "restarting"]) -> None:
        """Record and present a supervisor position or retry refusal."""
        self.presenter.present(self.schedule.record_queue_event(update), notice=True)

    def report_admission(self, attempt: AdmissionAttempt, notice: str | None) -> None:
        """Report waiting time before starting the compiler phase and its metrics."""
        attempt.admitted()
        report_transition(self, "admitted", notice)
        self.schedule.admitted()
        attempt.summary.admission(self.schedule.phase_started)

    def pulse(self, waiting_for: str = "a compile slot") -> None:
        """Offer a due pulse without postponing a ready reply."""
        event = self.schedule.take_due_event(waiting_for)
        if event is not None:
            self.presenter.present(event)


def report_transition(
    beat: AdmissionProgress, stage: Stage, detail: str | None = None
) -> None:
    """Present a transition without updating scheduling state."""
    beat.presenter.present(beat.schedule.observe(stage, detail), notice=True)


def retry_pacing(
    beat: AdmissionProgress, sleep: cabc.Callable[[float], None]
) -> RetryPacing:
    """Bind the retry loop to a pulse-aware pause and refusal observer.

    Returns
    -------
    RetryPacing
        Two callbacks scoped to this admission attempt.
    """
    return RetryPacing(
        functools.partial(paced_sleep, beat, sleep),
        beat.report_queue,
    )


def paced_sleep(
    beat: AdmissionProgress, sleep: cabc.Callable[[float], None], delay: float
) -> None:
    """Split an admission backoff at pulse deadlines without making requests."""
    end = beat.schedule.clock() + delay
    while delay > 0:
        beat.pulse()
        chunk = min(delay, beat.schedule.timeout())
        if chunk > 0:
            sleep(chunk)
        delay = min(delay - chunk, end - beat.schedule.clock())
    beat.pulse()

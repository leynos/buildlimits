"""Present admission observations without coupling scheduling to stderr.

One AdmissionProgress retains the supervisor position and retry notices for
the logical invocation. The adapter passes its writer here and supplies the
same clock to the scheduler and the retry loop.
"""

import functools
import time
import typing as typ

from buildlimits.adapter_progress import render
from buildlimits.adapter_retry import RetryPacing
from buildlimits.heartbeat import Heartbeat
from buildlimits.heartbeat_writer import Delivery, ProgressWriter

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.adapter_progress import ProgressEvent, Stage


_DEDUPLICATED_NOTICE_STAGES = frozenset({"busy", "restarting"})


class ProgressPresenter:
    """Render observations and deduplicate accepted refusal notices.

    Busy and restarting notices remain retryable after a rejected writer offer.
    The presenter remembers either stage only after the writer accepts it.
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

    def record_queue_position(self, position: int) -> None:
        """Store and present the position from a queued reply.

        Examples
        --------
        >>> admission = AdmissionProgress("demo", 1.0)
        >>> admission.record_queue_position(2)
        >>> admission.schedule.ahead
        2
        """
        self.schedule.set_queue_position(position)
        report_transition(self, "queued")

    def record_refusal(self, stage: typ.Literal["busy", "restarting"]) -> None:
        """Leave the previous queue before reporting a supervisor refusal."""
        self.schedule.clear_queue_position()
        report_transition(self, stage)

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
        beat.record_refusal,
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

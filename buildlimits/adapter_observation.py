"""Present admission observations without coupling scheduling to stderr.

One AdmissionProgress retains the supervisor position and retry notices for
the logical invocation. The adapter passes its writer here and supplies the
same clock to the scheduler and the retry loop.
"""

import time
import typing as typ

from buildlimits.adapter_progress import render
from buildlimits.heartbeat import Heartbeat
from buildlimits.heartbeat_writer import Delivery, ProgressWriter

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.adapter_progress import Stage


class AdmissionProgress:
    """Bind admission facts and a notice policy to one invocation."""

    def __init__(
        self,
        label: str,
        interval: float,
        clock: cabc.Callable[[], float] = time.monotonic,
        *,
        writer: ProgressWriter | None = None,
    ) -> None:
        """Begin the waiting phase without assuming a queue position."""
        self.schedule = Heartbeat(label, interval, clock)
        self.writer = writer if writer is not None else ProgressWriter(None)
        self.ahead: int | None = None
        self.announced: set[Stage] = set()

    def admitted(self) -> None:
        """Discard the last queue position and start active timing."""
        self.ahead = None
        self.schedule.admitted()

    def pulse(self, waiting_for: str = "a compile slot") -> None:
        """Offer a due pulse without postponing a ready reply."""
        event = self.schedule.take_due_event(waiting_for, ahead=self.ahead)
        if event is not None:
            self.writer.report(render(event))


def report_transition(
    beat: AdmissionProgress, stage: Stage, detail: str | None = None
) -> None:
    """Record every transition, announcing each accepted refusal reason once."""
    if stage in {"busy", "restarting"}:
        beat.ahead = None
    line = render(beat.schedule.observe(stage, detail, ahead=beat.ahead))
    if stage in beat.announced or line is None:
        return
    result = beat.writer.report(line, notice=True)
    if result is Delivery.ACCEPTED and stage in {"busy", "restarting"}:
        beat.announced.add(stage)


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

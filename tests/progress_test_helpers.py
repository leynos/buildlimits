"""Shared schedule-offer recording and stepped clocks for progress tests."""

import dataclasses

from buildlimits.heartbeat_writer import Delivery, ProgressWriter


@dataclasses.dataclass(slots=True)
class ProgressClock:
    """Advance each observation while exposing the last timestamp.

    For example, ProgressClock(step=0.2) yields 0.2 on its first call.
    """

    step: float = 1.0
    time: float = 0.0

    def __call__(self) -> float:
        """Advance one step and return the new observation timestamp.

        Returns
        -------
        float
            The current synthetic monotonic time.
        """
        self.time += self.step
        return self.time


class RecordingWriter(ProgressWriter):
    """Collect schedule offers independently of the transport's drop policy."""

    def __init__(self) -> None:
        """Record all offered lines synchronously."""
        super().__init__(None)
        self.lines: list[str] = []

    def report(self, line: str | None, *, notice: bool = False) -> Delivery:
        """Accept each scheduled pulse and one-time notice.

        Returns
        -------
        Delivery
            Submission status for the adapter's notice policy.
        """
        if line is None:
            return Delivery.DROPPED
        self.lines.append(line)
        return Delivery.ACCEPTED

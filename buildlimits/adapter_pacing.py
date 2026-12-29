"""Coordinate retry sleeps with admission observation deadlines.

Only the adapter retry boundary uses these callbacks. Presentation remains in
adapter_observation, and this module owns no diagnostic writer or transport.
"""

import functools
import typing as typ

from buildlimits.adapter_retry import RetryPacing

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.adapter_observation import AdmissionProgress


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

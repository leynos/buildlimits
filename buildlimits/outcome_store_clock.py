"""The wall and monotonic clock pair the writer and archiver read together.

Retention compares wall-clock ages while skew detection compares how far the
wall clock moved against a monotonic reading. Taking both from one small value
keeps the writer's state module free of clock construction and lets a test
inject either clock without patching the system's.

The boot identity and ``CLOCK_BOOTTIME`` reading live here too. The archiver
compares them across invocations, where no in-process monotonic baseline
survives, and it must use a clock that keeps counting while the host is
suspended — otherwise a laptop that slept for two days would look like a
two-day wall-clock jump.
"""

import dataclasses as dc
import time
import typing as typ
from pathlib import Path

from buildlimits.utc_text import utc_now

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt

__all__ = [
    "BOOT_ID_PATH",
    "BootReading",
    "BootState",
    "Clocks",
    "OperationTimer",
    "system_boot_id",
    "system_boottime",
]


type BootState = typ.Literal["recorded", "unavailable", "unreadable"]
"""How one boot-clock source answered.

``recorded`` carries a value, ``unavailable`` means the platform has no such
source, and ``unreadable`` means the source exists but its read failed.
"""


@dc.dataclass(frozen=True, slots=True)
class BootReading[ValueT]:
    """One boot-clock source read, with the state it answered in.

    Attributes
    ----------
    value : ValueT | None
        The reading, or None when no value could be read.
    state : BootState
        Which of the three answers this read is.
    """

    value: ValueT | None
    state: BootState


BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
"""Where Linux names the current boot.

The identifier changes on every reboot, so a baseline recorded before a reboot
cannot be compared with the boot time that follows: both clocks restarted.
"""


def system_boot_id() -> BootReading[str]:
    """Read the current boot's identifier and say how the read went.

    The state distinguishes a platform without the source from a source whose
    read failed, so the report can name which one applied no guard.

    Returns
    -------
    BootReading[str]
        The identifier when one was read, and the state of the read.
    """
    try:
        value = BOOT_ID_PATH.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return BootReading(None, "unavailable")
    except OSError, UnicodeError:
        return BootReading(None, "unreadable")
    if not value:
        return BootReading(None, "unreadable")
    return BootReading(value, "recorded")


def system_boottime() -> BootReading[float]:
    """Read ``CLOCK_BOOTTIME``, which keeps counting across suspend.

    As with the boot identity, a platform without the clock and a failed read
    are named separately, so the report can say which one applied no guard.

    Returns
    -------
    BootReading[float]
        Seconds since boot including suspended time, and the state of the read.
    """
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    if clock is None:
        return BootReading(None, "unavailable")
    try:
        value = time.clock_gettime(clock)
    except OSError:
        return BootReading(None, "unreadable")
    return BootReading(value, "recorded")


class Clocks:
    """The clocks the writer and archiver read as a set.

    Parameters
    ----------
    wall : Callable[[], datetime] or None
        UTC clock, defaulting to the system wall clock.
    monotonic : Callable[[], float] or None
        Monotonic clock, defaulting to ``time.monotonic``.
    boot_id : Callable[[], BootReading[str]] or None
        Boot identifier source, defaulting to the kernel's.
    boottime : Callable[[], BootReading[float]] or None
        ``CLOCK_BOOTTIME`` source, defaulting to the system's.

    Examples
    --------
    >>> pair = Clocks()
    >>> pair.wall().tzinfo is not None
    True
    """

    def __init__(
        self,
        wall: cabc.Callable[[], dt.datetime] | None = None,
        monotonic: cabc.Callable[[], float] | None = None,
        boot_id: cabc.Callable[[], BootReading[str]] | None = None,
        boottime: cabc.Callable[[], BootReading[float]] | None = None,
    ) -> None:
        """Bind the clocks, falling back to the system's own."""
        self.wall = utc_now if wall is None else wall
        self.monotonic = time.monotonic if monotonic is None else monotonic
        self.boot_id = system_boot_id if boot_id is None else boot_id
        self.boottime = system_boottime if boottime is None else boottime


class OperationTimer:
    """Time the writer thread's operations, one after another.

    Only the worker owns one. Each ``lap`` ends an operation and starts the
    next, because one queued item can finish several.

    Examples
    --------
    >>> ticks = iter([1.0, 3.0])
    >>> OperationTimer(lambda: next(ticks)).lap()
    2.0
    """

    def __init__(self, monotonic: cabc.Callable[[], float]) -> None:
        """Start timing on the given monotonic clock."""
        self._monotonic = monotonic
        self._began = monotonic()

    def restart(self) -> None:
        """Begin an operation now, dropping the time since the last one."""
        self._began = self._monotonic()

    def lap(self) -> float:
        """End the current operation and begin the next.

        Returns
        -------
        float
            How long the ended operation took.
        """
        now = self._monotonic()
        elapsed, self._began = now - self._began, now
        return elapsed

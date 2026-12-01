"""Clock readings and policies shared by the clock-sensitive tests.

A reading pairs the wall time relative to the shared test moment with the boot
time, so the guard, the persisted baseline and the retention paths compare the
same pairs. Keeping the fixtures here stops one test module from importing
another, which would tie the files to each other's layout.
"""

import typing as typ

from outcome_archive_helpers import NOW, layout, policy
from outcome_test_helpers import attributed_record

from buildlimits.outcome_archive import RunOptions, run_retain
from buildlimits.outcome_archive_clock_guard import ClockReading
from buildlimits.outcome_store_clock import BootReading

if typ.TYPE_CHECKING:
    import datetime as dt
    from pathlib import Path

    from buildlimits.outcome_archive_report import RunReport
    from buildlimits.outcome_retention import RetentionPolicy

__all__ = [
    "BOOT",
    "BOOTTIME",
    "DAY",
    "FRESH",
    "no_age",
    "reading",
    "retain",
]

BOOT = "boot-one"
BOOTTIME = 10_000.0
DAY = 86_400.0
FRESH = attributed_record(observed_at=NOW)


def reading(skew: dt.timedelta, boottime: float, boot: str = BOOT) -> ClockReading:
    """Build one reading relative to the shared test moment.

    Returns
    -------
    ClockReading
        The reading the guard compares.
    """
    return ClockReading(boot_id=boot, wall=NOW + skew, boottime=boottime)


def retain(
    root: Path,
    retention: RetentionPolicy,
    *,
    reading: ClockReading,
    dry_run: bool = False,
) -> RunReport:
    """Run retention with the clock reading the test supplies.

    Returns
    -------
    RunReport
        The run report.
    """
    return run_retain(
        layout(root),
        retention,
        RunOptions(
            now=reading.wall,
            dry_run=dry_run,
            boot_id=lambda: BootReading(reading.boot_id, "recorded"),
            boottime=lambda: BootReading(reading.boottime, "recorded"),
        ),
    )


def no_age(retention_bytes: int = 0) -> RetentionPolicy:
    """Return a policy that leaves age eviction out of the way.

    Returns
    -------
    RetentionPolicy
        The fixture policy.
    """
    return policy(1_000_000, max_age_days=0, max_bytes=retention_bytes)

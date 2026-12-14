"""The numbers that tie a supervisor stop to its start-up and its adapters.

A graceful stop waits for every running compiler group, so systemd must never
bound it (ADR 001): killing a token owner with work unaccounted would uncover
that work. The stop is bounded in what it *reports*, not in how long it waits.
The numbers below keep that report, the successor's start-up and the adapters'
patience in one deliberate relationship; ADR 018 explains each, and
``tests/test_stop_bounds_contract.py`` pins them.
"""

# The unit's ``TimeoutStopSec``. Only the contract test and the documentation
# read it: the supervisor never sets it, but the decision lives with the code
# whose behaviour depends on it.
SYSTEMD_STOP_TIMEOUT = "infinity"

# The unit's ``TimeoutStartSec`` is the drain timeout plus this allowance for
# bounded manager queries and local set-up.
START_MARGIN_SECONDS = 60.0

# An adapter that finds no supervisor must outlast the successor's start-up by
# at least this much, so a restart gap never fails a build.
ADAPTER_MARGIN_SECONDS = 60.0

# A stop is "blocked" once it has lasted this many drain timeouts.
BLOCKED_FACTOR = 5.0

# Reports never come less often than this, however long the drain timeout.
MAX_REPORT_INTERVAL_SECONDS = 60.0


def start_budget(drain_timeout_seconds: float) -> float:
    """Return the time systemd allows a supervisor to become ready.

    Parameters
    ----------
    drain_timeout_seconds : float
        The configured drain timeout.

    Returns
    -------
    float
        Seconds, as the unit's ``TimeoutStartSec`` computes them.

    Examples
    --------
    >>> start_budget(120.0)
    180.0
    """
    return drain_timeout_seconds + START_MARGIN_SECONDS

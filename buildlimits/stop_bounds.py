"""Staging constants for supervisor stop reports (ADR 018).

``StopBounds.from_drain_timeout`` in :mod:`buildlimits.stop_watch` marks a
stop blocked after ``BLOCKED_FACTOR`` drain timeouts and caps the interval
between reports at ``MAX_REPORT_INTERVAL_SECONDS``. The contract in
``tests/test_stop_bounds_contract.py`` checks the resulting schedule against
adapter patience and the documented systemd unit.
"""

# A stop is "blocked" once it has lasted this many drain timeouts.
BLOCKED_FACTOR = 5.0

# Reports never come less often than this, however long the drain timeout.
MAX_REPORT_INTERVAL_SECONDS = 60.0

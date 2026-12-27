"""Constants used to derive stages and repeat intervals for stop reports."""

# A stop is "blocked" once it has lasted this many drain timeouts.
BLOCKED_FACTOR = 5.0

# Reports never come less often than this, however long the drain timeout.
MAX_REPORT_INTERVAL_SECONDS = 60.0

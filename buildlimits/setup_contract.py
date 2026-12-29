"""Shared standalone setup failure and packaged asset identities.

The command boundary selects ASSETS and passes it into rendering and checks.
Options, probes and publication use SetupError for actionable refusals.
"""

from pathlib import Path

ASSETS = Path(__file__).with_name("units")
CACHE_UNIT = "buildlimits-sccache.service"
ARCHIVE_UNIT = "buildlimits-outcome-archive"
MIN_NOFILE = 65536


class SetupError(Exception):
    """The selected installation cannot safely use this configuration."""

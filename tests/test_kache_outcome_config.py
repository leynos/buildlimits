"""Recording is allowed under kache only where its event log can be found."""

from pathlib import Path

import pytest

from buildlimits import config


def _validated(**settings: object) -> None:
    """Validate one configuration built from plain settings."""
    config.validate(config.from_mapping({"cache_outcomes": "record", **settings}))


def test_recording_is_accepted_for_kache_with_a_named_store() -> None:
    """The store names the log the supervisor reads."""
    _validated(
        cache_mode="kache",
        kache_socket="/run/kache.sock",
        kache_cache_dir="/var/cache/kache",
    )


def test_recording_under_kache_needs_the_store_that_holds_the_log() -> None:
    """Without ``kache_cache_dir`` there is no event log to read."""
    with pytest.raises(config.ConfigError, match="kache_cache_dir"):
        _validated(cache_mode="kache", kache_socket="/run/kache.sock")


@pytest.mark.parametrize("mode", ["direct"])
def test_recording_still_needs_a_cache_that_can_be_observed(
    tmp_path: Path, mode: str
) -> None:
    """A mode with no per-request evidence cannot record."""
    with pytest.raises(config.ConfigError, match='requires cache_mode="sccache"'):
        _validated(cache_mode=mode)

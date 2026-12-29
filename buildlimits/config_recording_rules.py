"""Configuration rules for selecting a usable outcome-recording source."""

import typing as typ

if typ.TYPE_CHECKING:
    from buildlimits.config import SupervisorConfig


RECORDING_ERROR = (
    'cache_outcomes="record" requires cache_mode="sccache" or '
    'cache_mode="kache" with kache_cache_dir'
)


def can_record(config: SupervisorConfig) -> bool:
    """Say whether outcome recording has an evidence source in this mode.

    kache labels come from the event log in its store, so it needs the store's
    directory; sccache needs nothing further.

    Returns
    -------
    bool
        ``True`` when recording is off or its evidence source is configured.

    Examples
    --------
    >>> from buildlimits.config import SupervisorConfig
    >>> can_record(SupervisorConfig())
    True
    >>> can_record(SupervisorConfig(cache_mode="direct", cache_outcomes="record"))
    False
    """
    if config.cache_outcomes != "record":
        return True
    sources = {"sccache": True, "kache": config.kache_cache_dir is not None}
    return sources.get(config.cache_mode, False)

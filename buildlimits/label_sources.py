"""Choose the per-request source that observes each cache mode (ADR 014).

The single public function, :func:`label_source`, joins the mode decision to
the :class:`~buildlimits.request_labels.LabelSource` collaborators. It selects
the shim-based ``RequestLabels`` and ``NO_LABELS`` from
:mod:`buildlimits.request_labels`, or the kache event-log source from
:mod:`buildlimits.kache_labels`. Sccache uses the shim; kache uses its event
log when ``kache_cache_dir`` is set; all other configurations keep the counter
window. The composition root calls start to anchor the current end of
``events.jsonl`` before admission. Later refreshes happen when a group ends.

This composition edge selects the default wall clock because kache timestamps
are RFC3339 epoch times. Tests can inject a clock to control request windows.
The default OSFileReader supplies bounded nonblocking reads of the local store,
whose path this configuration owns. Tests can inject the FileReader port to
exercise unavailable or changing files without changing attribution policy.
"""

import time
import typing as typ

from buildlimits.kache_file import OSFileReader
from buildlimits.kache_labels import EVENTS_FILE, KacheLabels
from buildlimits.request_labels import NO_LABELS, RequestLabels

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.config import SupervisorConfig
    from buildlimits.kache_file import FileReader
    from buildlimits.request_labels import LabelSource


def label_source(
    settings: SupervisorConfig,
    process_id: int,
    *,
    reader: FileReader | None = None,
    clock: cabc.Callable[[], float] | None = None,
) -> LabelSource:
    """Choose how this mode's cached requests are labelled per request.

    sccache runs its compiler through a shim; kache is labelled from the event
    log in the store it writes. A mode with neither keeps the counter window.

    Parameters
    ----------
    settings : SupervisorConfig
        The supervisor's configuration.

    process_id : int
        Supervisor process identifier for marker ownership.

    reader : FileReader | None
        Optional kache event reader, defaulting to OSFileReader.
    clock : Callable[[], float] | None
        Optional kache epoch clock, defaulting to time.time.

    Returns
    -------
    LabelSource
        The source for ``settings``, or one that never labels.

    Examples
    --------
    >>> from buildlimits.config import SupervisorConfig
    >>> label_source(SupervisorConfig(cache_mode="direct"), 42) is NO_LABELS
    True
    """
    if settings.cache_mode == "sccache":
        return RequestLabels(settings.socket_path.parent, process_id)
    if settings.cache_mode == "kache" and settings.kache_cache_dir is not None:
        return KacheLabels(
            settings.kache_cache_dir / EVENTS_FILE,
            reader=OSFileReader() if reader is None else reader,
            clock=time.time if clock is None else clock,
        )
    return NO_LABELS

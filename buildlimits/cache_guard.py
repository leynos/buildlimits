"""The containment observer port for admitted compiler scopes.

``cache_backends`` selects a ``ContainmentObserver`` for ``groups``. The kache
adapter supplies its observer from ``kache_guard``. It reports uncovered
processes to ``status`` and never authorizes a token return.

``admitted_group_ids`` lists identifiers of groups still held by admission.
``supervisor_polling`` and ``supervisor_placement`` call ``refresh_guard`` to
update the selected observer against that list when one is installed.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.groups import Groups


class ReadContainment(typ.Protocol):
    """Query membership without updating observer or journal state."""

    def __call__(self, identifiers: cabc.Iterable[str], /) -> tuple[int, ...]:
        """Return uncovered processes or raise CacheError on unreadable membership."""
        ...


class RefreshContainment(typ.Protocol):
    """Record an observation and report changes or unavailable membership."""

    def __call__(self, identifiers: cabc.Iterable[str], /) -> None:
        """Update the adapter's observation and journal baseline."""
        ...


@dc.dataclass(frozen=True, slots=True)
class ContainmentObserver:
    """Observe uncovered processes without authorizing any token return.

    The read port observe raises CacheError if membership is unavailable and
    never records state. The command refresh alone records observations and
    the journal baseline. Its adapter reports failures while retaining the
    last observation.
    """

    observe: ReadContainment
    refresh: RefreshContainment
    status_prefix: typ.Literal["stray_cache", "stray_kache"] = "stray_cache"


type ScopeResolver = cabc.Callable[[cabc.Iterable[str]], list[Path]]
type SliceDirectory = cabc.Callable[[], Path | None]
type ObserverFactory = cabc.Callable[
    [ScopeResolver, SliceDirectory], ContainmentObserver
]


def refresh_guard(groups: Groups) -> None:
    """Refresh held-group observations when this configuration is guarded.

    Parameters
    ----------
    groups : Groups
        The group registry holding the settings, the backend and the reading.
    """
    if groups.guard is not None:
        groups.guard.refresh(admitted_group_ids(groups))


def admitted_group_ids(groups: Groups) -> list[str]:
    """List held group identifiers for the selected containment adapter.

    Parameters
    ----------
    groups : Groups
        The group registry.

    Returns
    -------
    list[str]
        The identifier of every group whose scope has not yet emptied.
    """
    return list(groups.running)

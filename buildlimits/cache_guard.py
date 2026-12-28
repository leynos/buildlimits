"""The containment observer port for admitted compiler scopes.

``cache_backends`` selects a ``ContainmentObserver`` for ``groups``. The kache
adapter supplies its observer from ``kache_guard``. It reports uncovered
processes to ``status`` and never authorizes a token return.

``admitted_scopes`` lists identifiers of groups still held by admission.
``supervisor_polling`` and ``supervisor_placement`` call ``refresh_guard`` to
update the selected observer against that list when one is installed.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.groups import Groups


@dc.dataclass(frozen=True, slots=True)
class ContainmentObserver:
    """Observe uncovered processes without authorizing any token return.

    Both callbacks share the selected adapter's observation state. Only
    refresh may update the journal baseline. The status key identifies the
    adapter's public observation field.
    """

    observe: cabc.Callable[[cabc.Iterable[str]], tuple[int, ...]]
    refresh: cabc.Callable[[cabc.Iterable[str]], None]
    status_key: str = "stray_cache_processes"


type ObserverFactory = cabc.Callable[[Groups], ContainmentObserver]


def refresh_guard(groups: Groups) -> None:
    """Refresh held-group observations when this configuration is guarded.

    Parameters
    ----------
    groups : Groups
        The group registry holding the settings, the backend and the reading.
    """
    if groups.guard is not None:
        groups.guard.refresh(admitted_scopes(groups))


def admitted_scopes(groups: Groups) -> list[str]:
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

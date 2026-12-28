"""The containment observer port for admitted compiler scopes.

``cache_backends`` selects a ``ContainmentObserver`` for ``groups``. The kache
adapter supplies its observer from ``kache_guard``. It reports uncovered
processes to ``status`` and never authorizes a token return.

``admitted_scopes`` lists directories of groups still held by admission.
``supervisor_polling`` and ``supervisor_placement`` call ``refresh_guard`` to
update the selected observer against that list when one is installed.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.groups import Groups


@dc.dataclass(frozen=True, slots=True)
class ContainmentObserver:
    """Observe uncovered processes without authorizing any token return.

    Both callbacks share the selected adapter's observation state. Only
    refresh may update the journal baseline. The optional backend name
    identifies observations with a product-specific status contract.
    """

    observe: cabc.Callable[[Path | None, cabc.Iterable[Path]], tuple[int, ...]]
    refresh: cabc.Callable[[Path | None, cabc.Iterable[Path]], None]
    backend_name: str | None = None


def refresh_guard(groups: Groups) -> None:
    """Read the slice again when this configuration is guarded.

    Parameters
    ----------
    groups : Groups
        The group registry holding the settings, the backend and the reading.
    """
    if groups.guard is not None:
        groups.guard.refresh(groups.slice_dir, admitted_scopes(groups))


def admitted_scopes(groups: Groups) -> list[Path]:
    """List the scopes admission still holds, which the guard treats as covered.

    Parameters
    ----------
    groups : Groups
        The group registry.

    Returns
    -------
    list[Path]
        The scope directory of every group whose scope has not yet emptied.
    """
    return [running.scope_dir for running in groups.running.values()]

"""Build the cache backend a configured mode names.

This is the composition root for cache adapters, kept out of
:mod:`buildlimits.supervisor` so that adding a backend is one table entry and
one branch here rather than another layer in the event loop's own module.

select returns the composition backend, optional managed detached adapter and
optional containment observer. Direct mode has neither optional port. Kache
supplies observation without managed detached control; sccache supplies managed
detached control without containment observation.

See ``docs/adrs/adr-0006-kache-cache-backend.md``.
"""

import dataclasses as dc
import typing as typ

from buildlimits.cache_backend import CacheBackend, DirectCache
from buildlimits.cache_modes import is_cache
from buildlimits.kache import Kache
from buildlimits.kache_guard import Strays, bind_observer
from buildlimits.sccache import ManagedSccache

if typ.TYPE_CHECKING:
    from pathlib import Path

    from buildlimits import cache_backend, cache_guard, config, systemd


@dc.dataclass(frozen=True, slots=True)
class Backends:
    """The adapters one configuration selects.

    Attributes
    ----------
    composition : CacheBackend
        The backend that composes admitted compiler groups and answers health.
    managed : DetachedCacheBackend | None
        Control and accounting for work that can outlive a group.
    guard : ObserverFactory | None
        Optional factory receiving explicit scope and slice path providers.
    observer_kind : Literal["cache", "kache"]
        Provenance supplied to status rendering for compatible wire fields.
    """

    composition: CacheBackend
    managed: cache_backend.DetachedCacheBackend | None = None
    guard: cache_guard.ObserverFactory | None = None
    observer_kind: typ.Literal["cache", "kache"] = "cache"

    def __post_init__(self) -> None:
        """Validate control ownership.

        Raises
        ------
        ValueError
            When composition and detached accounting do not agree.
        """
        expected = None if self.composition.in_scope_work else self.composition
        if self.managed is not expected:
            msg = "detached work requires the selected backend's control port"
            raise ValueError(msg)


def select(settings: config.SupervisorConfig, manager: systemd.UserManager) -> Backends:
    """Build the adapters for a configuration's ``cache_mode``.

    Parameters
    ----------
    settings : SupervisorConfig
        The supervisor's settings.
    manager : UserManager
        The user-manager port the sccache adapter's control verbs use.

    Returns
    -------
    Backends
        The composition backend and its optional capabilities.

    Examples
    --------
    >>> from buildlimits.config import SupervisorConfig
    >>> settings = SupervisorConfig(cache_mode="direct")
    >>> built = select(settings, typ.cast("systemd.UserManager", object()))
    >>> built.composition.name, built.managed
    ('direct', None)
    """
    if not is_cache(settings.cache_mode):
        return Backends(DirectCache())
    if settings.cache_mode == "kache":
        kache = Kache(
            settings.kache_executable,
            socket_path=settings.kache_socket,
            cache_dir=settings.kache_cache_dir,
        )
        strays = Strays()
        return Backends(
            kache,
            guard=lambda resolve, directory: bind_observer(strays, resolve, directory),
            observer_kind="kache",
        )
    managed = ManagedSccache(
        settings.sccache_unit,
        settings.sccache_socket,
        manager,
        executable=settings.sccache_executable,
        restart_barrier=settings.recovery_marker,
    )
    return Backends(managed, managed)


def barrier_identity(path: Path | None) -> str | None:
    """Identify the selected barrier, e.g. a configured marker's absolute name.

    Returns
    -------
    str | None
        Opaque identity compared only during adapter selection.
    """
    return None if path is None else str(path)

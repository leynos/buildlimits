"""Exercise real cache selection and production wiring for in-scope modes."""

import typing as typ
from unittest import mock

from buildlimits import cache_backends, supervisor_wiring
from buildlimits.config import SupervisorConfig
from buildlimits.metrics import Metrics

if typ.TYPE_CHECKING:
    from buildlimits import admission as admission_types
    from buildlimits import cache_backend, server_watch, systemd
    from buildlimits.metrics import MetricsPort


def selected_watch(
    mode: str,
    admission: admission_types.Admission,
    backend: cache_backend.CacheBackend | None = None,
    metrics: MetricsPort | None = None,
) -> server_watch.ServerWatch:
    """Compose a watch and fail on any detached-service construction.

    Returns
    -------
    ServerWatch
        The watch wired by the production factory with selected control.
    """
    settings = SupervisorConfig(cache_mode=mode)
    with mock.patch.object(
        cache_backends,
        "ManagedSccache",
        side_effect=AssertionError("unexpected detached service"),
    ):
        built = cache_backends.select(
            settings, typ.cast("systemd.UserManager", object())
        )
    if backend is None:
        backend = built.composition
    watch, _ = supervisor_wiring.watch_and_recovery(
        supervisor_wiring.Wiring(
            settings,
            lambda: 0.0,
            admission,
            metrics or Metrics(),
            built.managed,
            backend,
        )
    )
    return watch

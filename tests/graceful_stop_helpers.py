"""Build a fake-host supervisor for graceful-stop and stop-report tests.

``build_running`` wires the real ``Supervisor`` to fake cache and user-manager
ports, one running group and one waiting request, then replaces group handling
with ``RecordingGroups``. Tests use its controlled clock to drive stop ticks
and inspect replies, metrics and termination requests without a live user
manager.
"""

import dataclasses as dc
import typing as typ

from cache_unit_fake import STOPPED, CacheUnit
from pool_helpers import attach_pool
from request_helpers import crate_pending

from buildlimits import kache_guard
from buildlimits.admission import Group
from buildlimits.cache_backend import CacheBackend, DirectCache
from buildlimits.config import SupervisorConfig
from buildlimits.request_labels import NO_LABELS
from buildlimits.supervisor import Supervisor
from buildlimits.systemd import UserManager

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    from pathlib import Path

    from buildlimits.groups import Groups
    from buildlimits.request_labels import LabelSource


@dc.dataclass(slots=True)
class RecordingGroups:
    """A groups double that records which groups were terminated.

    The status path asks the registry which configuration and which backend it
    stands for, to decide whether a stray cache process could exist at all.
    The defaults answer ``direct`` with an in-scope backend, so the guard stays
    off; the fixture replaces both with the supervisor's own, so the double
    keeps reporting the configuration it is standing in for.

    Attributes
    ----------
    terminated : list[str]
        The identifiers of the groups this double was asked to terminate.
    running : dict[str, object]
        The scripted groups, keyed by identifier.
    settings : SupervisorConfig
        The configuration the registry reports to the status path.
    backend : CacheBackend
        The backend the registry reports, which decides whether the stray-cache
        guard runs at all.
    slice_dir : Path or None
        The compilers' slice the guard would scan, or ``None`` for no scope.
    guard : kache_guard.Strays
        The stray-process report the status document reads.
    labels : LabelSource
        No pending label reports during the scripted stop.
    terminate : collections.abc.Callable[[str], None]
        The termination entry point, bound in ``__post_init__`` to append to
        ``terminated`` instead of signalling a scope.
    """

    terminated: list[str] = dc.field(default_factory=list)
    running: dict[str, object] = dc.field(default_factory=dict)
    settings: SupervisorConfig = dc.field(
        default_factory=lambda: SupervisorConfig(cache_mode="direct")
    )
    backend: CacheBackend = dc.field(default_factory=DirectCache)
    slice_dir: Path | None = None
    guard: kache_guard.Strays = dc.field(default_factory=kache_guard.Strays)
    labels: LabelSource = NO_LABELS
    terminate: cabc.Callable[[str], None] = dc.field(init=False)

    def __post_init__(self) -> None:
        """Record a termination instead of signalling a scope."""
        self.terminate = self.terminated.append

    @staticmethod
    def advance(draining: object) -> list[str]:
        """Report no group as emptied.

        Returns
        -------
        list[str]
            Always empty.
        """
        del draining
        return []

    @staticmethod
    def remove(group_id: str) -> None:
        """Forget nothing: the scripted groups own no scope."""
        del group_id


def build_running(
    tmp_path: Path,
    clock: cabc.Callable[[], float],
    settings: SupervisorConfig | None = None,
) -> tuple[Supervisor, RecordingGroups]:
    """Build a supervisor with one running group (g1) and one pending request (1).

    Returns
    -------
    tuple[Supervisor, RecordingGroups]
        The supervisor and the double that records its terminations.
    """
    unit = CacheUnit(barrier=tmp_path / "cache-recovery", state=STOPPED)
    config = settings or SupervisorConfig(recovery_marker=unit.barrier)
    supervisor = Supervisor(config, UserManager(unit.runner), clock=clock)
    groups = RecordingGroups(settings=supervisor.settings, backend=supervisor.backend)
    supervisor.groups = typ.cast("Groups", groups)
    attach_pool(supervisor)
    supervisor.admission.groups["g1"] = Group("g1", 1, b"+", cached=False)
    supervisor.requests.pending[1] = crate_pending(1, "g1")
    return supervisor, groups

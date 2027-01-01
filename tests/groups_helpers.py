"""A scripted group registry for the supervisor's direct effect tests.

The real :class:`buildlimits.groups.Groups` owns systemd scope placement, a
selector and a backend. A test that drives one effect handler wants none of
that: it wants to say whether placement succeeds and to watch the order of the
effects around it. This module holds that double so the effect tests and the
guard tests can share one definition rather than drift apart.

The live placement tests also share ``FakeHeldChild``,
``RecordingScopeManager`` and ``placing_groups``. Those fixtures drive the real
registry while keeping fork, scope and custody effects under test control.

``settings`` and ``backend`` are the two members the stray-process guard reads
to decide whether it has anything to read at all. Their defaults are the
detached case, so a launch that is not about the guard never touches the slice.
"""

import dataclasses as dc
import typing as typ
from pathlib import Path

from pool_helpers import attach_pool
from request_helpers import crate_pending

from buildlimits import kache_guard
from buildlimits.admission import Group
from buildlimits.config import SupervisorConfig
from buildlimits.groups import Groups, PlacementFailure
from buildlimits.request_labels import NO_LABELS
from buildlimits.sccache import ManagedSccache
from buildlimits.utc_text import utc_now

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt
    import selectors

    from buildlimits.cache_backend import CacheBackend
    from buildlimits.group_placement import CustodyArm
    from buildlimits.groups import Running
    from buildlimits.request_labels import LabelSource
    from buildlimits.requesters import Pending
    from buildlimits.supervisor import Supervisor
    from buildlimits.systemd import UserManager


def refuse_fork(_spec: object) -> None:
    """Fail as a fork does when the process limit is reached.

    A placement test needs the spawn path to stop at a known point, so this
    stands in for ``launch.spawn_held`` and raises exactly what an exhausted
    process limit raises.

    Raises
    ------
    OSError
        Always, standing in for resource exhaustion at fork.
    """
    raise OSError(11, "Resource temporarily unavailable")


class FakeHeldChild:
    """Record abandonment for a placement child whose barrier stays closed."""

    # Above the kernel's largest ``pid_max``, so no process can own this PID.
    pid = 4_194_305

    def __init__(self) -> None:
        """Start with an unreleased child."""
        self.abandoned = False
        self.abandon_calls = 0

    def abandon(self) -> None:
        """Record cleanup of the held launch child."""
        self.abandoned = True
        self.abandon_calls += 1


class RecordingScopeManager:
    """Record transient scope creation requests for placement tests."""

    def __init__(self) -> None:
        """Start with an empty list of scope requests."""
        self.calls: list[tuple[str, int, str]] = []

    def start_scope(self, unit: str, pid: int, slice_unit: str) -> None:
        """Record the scope, child and parent slice provided to systemd."""
        self.calls.append((unit, pid, slice_unit))


def placing_groups(
    selector: selectors.BaseSelector,
    manager: object | None = None,
    *,
    scope_dir: Path = Path("/sys/fs/cgroup/compilers.slice"),
    custody_arm: CustodyArm | None = None,
) -> Groups:
    """Build real Groups with replaceable system and custody ports.

    Returns
    -------
    Groups
        A real registry with replaceable system and custody ports.

    Examples
    --------
    A recording manager can drive one placement attempt::

        groups = placing_groups(selector, RecordingScopeManager())
        assert groups.slice_dir is not None
    """
    groups = Groups(
        SupervisorConfig(),
        typ.cast(
            "UserManager",
            manager if manager is not None else RecordingScopeManager(),
        ),
        selector,
        lambda: 0.0,
    )
    groups.slice_dir = scope_dir
    if custody_arm is not None:
        groups.custody_arm = custody_arm
    return groups


@dc.dataclass(slots=True)
class FakeGroups:
    """A groups double that scripts whether placement succeeds.

    Parameters
    ----------
    order : list[str]
        Effects are appended here as they happen, in call order.
    placed : object or None
        What :meth:`place` returns. ``None`` scripts a failed placement, which
        is the case that returns the token and refuses the request; any other
        value scripts a success.
    terminate : Callable[[str], None]
        Records a terminate request for a group identifier.
    settings : SupervisorConfig
        Read by the guard to decide whether this configuration can leave a
        cache process in a scope. Defaults to the detached case, which cannot.
    backend : CacheBackend
        Read by the guard for the same capability. Defaults to the detached
        adapter, matching ``settings``.
    slice_dir : Path or None
        The compilers slice the guard reads, or ``None`` before start-up has
        established it.
    guard : kache_guard.Strays
        The reading the guard keeps, so a test can assert what a launch saw.
    running : dict[str, object]
        The groups whose scopes admission holds, as the guard's coverage.
    labels : LabelSource
        No shim diagnostics are pending unless the test installs a source.
    on_place : Callable[[], None]
        Run at the point the real registry blocks on the systemd scope call,
        so a test can model time passing while placement is in progress.
    """

    order: list[str]
    placed: object | None
    terminate: cabc.Callable[[str], None] = dc.field(default=lambda _group_id: None)
    on_place: cabc.Callable[[], None] = dc.field(default=lambda: None)
    settings: SupervisorConfig = dc.field(default_factory=SupervisorConfig)
    backend: CacheBackend = dc.field(
        default_factory=lambda: ManagedSccache("x.service", Path("/x.sock"))
    )
    slice_dir: Path | None = None
    guard: kache_guard.Strays = dc.field(default_factory=kache_guard.Strays)
    running: dict[str, object] = dc.field(default_factory=dict)
    wall_clock: cabc.Callable[[], dt.datetime] = utc_now
    labels: LabelSource = NO_LABELS

    def place(
        self, entry: Pending, group_id: str, *, cached: bool
    ) -> Running | PlacementFailure | object:
        """Report the scripted placement outcome, admitting ``entry`` on success.

        Parameters
        ----------
        entry : Pending
            The request being placed. It is admitted to ``group_id`` only when
            the scripted outcome is a success, so a failed placement leaves the
            request's group unset exactly as the real registry does.
        group_id : str
            The identifier the group would be placed under.
        cached : bool
            Whether the group was composed with a cache.

        Returns
        -------
        Running | PlacementFailure | object
            The scripted placement result; ``None`` input is translated into a
            typed generic placement failure for the real supervisor handler.
        """
        del cached
        # The real registry blocks here while systemd creates the scope.
        self.on_place()
        if self.placed is None:
            return PlacementFailure("scripted placement failure")
        entry.group_id = group_id
        return self.placed

    def cache_notice(self, entry: Pending, *, cached: bool) -> str:
        """Record the cache-notice effect for direct-cache scenarios.

        Parameters
        ----------
        entry : Pending
            The request being admitted.
        cached : bool
            Whether the group was composed with a cache.

        Returns
        -------
        str
            Always empty: a scripted group has no notice to give.
        """
        del entry, cached
        self.order.append("cache_notice")
        return ""

    def abandon_held(self, running: Running) -> None:
        """Record that a placed child was abandoned before release.

        Parameters
        ----------
        running : Running
            The placed group whose requester had already gone.
        """
        running.exec_error = None
        self.order.append("abandon")

    @staticmethod
    def advance(draining: cabc.Set[str]) -> list[str]:
        """Report no scope as empty yet, so admission keeps every group.

        The real registry reads the slice and reports the draining groups whose
        processes have all exited. A scripted double places nothing, so its
        scopes never empty on their own; a test that wants an ending drives
        ``Admission.group_emptied`` directly.

        Parameters
        ----------
        draining : Set[str]
            The group identifiers whose leaders have ended.

        Returns
        -------
        list[str]
            Always empty.
        """
        del draining
        return []

    def release(self, running: object) -> None:
        """Record that the group was released.

        The return value is ``None`` rather than ``False``, because the caller
        treats only an explicit ``False`` as a release failure and a scripted
        double has none of the real registry's failure modes.

        Parameters
        ----------
        running : object
            The placed group being released.
        """
        del running
        self.order.append("release")


def admit_group(supervisor: Supervisor, groups: FakeGroups) -> None:
    """Put group ``g1`` for request 1 one step from placement.

    Parameters
    ----------
    supervisor : Supervisor
        The supervisor under test; it gets a scripted pool.
    groups : FakeGroups
        The registry that will be asked to place the group.
    """
    supervisor.groups = typ.cast("Groups", groups)
    supervisor.requests.pending[1] = crate_pending(1)
    supervisor.admission.groups["g1"] = Group("g1", 1, b"a", cached=False)
    attach_pool(supervisor)

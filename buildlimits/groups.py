"""OS handling for compiler groups: launch, reap and terminate scopes."""

import contextlib
import dataclasses as dc
import os
import selectors
import typing as typ

from buildlimits import group_drain, group_exec, kache_guard, launch
from buildlimits.cache_backend import CacheBackend, DirectCache
from buildlimits.descriptors import close_all
from buildlimits.drain_metrics import DrainMetrics
from buildlimits.effects import Exit
from buildlimits.group_compose import cache_notice, compose_launch
from buildlimits.group_compose import launch_spec as build_launch_spec
from buildlimits.journal import log
from buildlimits.journal_priority import Priority
from buildlimits.lease_custody import (
    CustodyRefusal,
    arm_custody,
)
from buildlimits.lease_custody import arm_request_custody as _arm_request_custody
from buildlimits.oom_rank import OomRanker, warning_ranker
from buildlimits.request_collector import scope_unit
from buildlimits.request_labels import NO_LABELS
from buildlimits.utc_text import utc_now

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import datetime as dt
    from pathlib import Path

    from buildlimits.config import SupervisorConfig
    from buildlimits.group_compose import LaunchCommand
    from buildlimits.request_labels import LabelSource
    from buildlimits.requesters import Pending
    from buildlimits.systemd import UserManager


@dc.dataclass(slots=True)
class Running:
    """The operating-system side of an admitted group.

    Attributes
    ----------
    group_id : str
        The admission group identifier.
    request_id : int
        The request it serves.
    scope_dir : Path
        The scope's control-group directory.
    child : launch.HeldChild
        The launch child, later the group's leader.
    kill_at : float | None
        When to escalate a termination to ``SIGKILL``.
    exec_error : str | None
        Bounded setup diagnostic retained when a held launch is abandoned.
    """

    group_id: str
    request_id: int
    scope_dir: Path
    child: launch.HeldChild
    kill_at: float | None = None
    exec_error: str | None = None


@dc.dataclass(frozen=True, slots=True)
class PlacementFailure:
    """A bounded refusal returned when a group could not be placed."""

    message: str
    failure_category: str = "scope_placement"


@dc.dataclass(slots=True)
class Groups:
    """Every admitted group whose scope has not yet emptied.

    Slots keep each group record's layout closed, matching the rest of the
    package. A suite that substitutes ``reap``, ``terminate`` or ``advance``
    patches the class rather than the instance: a slotted instance refuses a
    method rebound on it, while the class attribute is still replaceable.

    Parameters
    ----------
    settings : SupervisorConfig
        The supervisor's configuration.
    manager : UserManager
        The user manager port, which creates scopes.
    selector : selectors.BaseSelector
        The event loop's selector, which watches each launch child's error
        pipe.
    clock : Callable[[], float]
        A monotonic clock.
    backend : CacheBackend
        The cache every cached group is composed with. The composition root
        supplies it, so this module names no product.
    drain_metrics : DrainMetrics
        Shared operation observer for scope control.
    running : dict[str, Running]
        Groups whose scope has not yet emptied, by group identifier.
    slice_dir : Path or None
        The compilers' slice, known once the supervisor passes its barrier.
    oom_ranker : OomRanker
        Raises each launch child's ``oom_score_adj``; see :mod:`buildlimits.oom_rank`.
    guard : kache_guard.Strays
        The last reading of kache processes no admitted scope covers. It is
        only refreshed when the configured backend is in-scope, because only
        such a backend can start a kache process from inside a group.
    labels : LabelSource
        Per-request shim and marker state, or a source that never labels.
    process_id : int
        The supervisor's process identifier, which names its scopes and markers.
    """

    settings: SupervisorConfig
    manager: UserManager
    selector: selectors.BaseSelector
    clock: cabc.Callable[[], float]
    backend: CacheBackend = dc.field(default_factory=DirectCache)
    drain_metrics: DrainMetrics = dc.field(default_factory=DrainMetrics)
    running: dict[str, Running] = dc.field(default_factory=dict)
    slice_dir: Path | None = None
    guard: kache_guard.Strays = dc.field(default_factory=kache_guard.Strays)
    wall_clock: cabc.Callable[[], dt.datetime] = utc_now
    oom_ranker: OomRanker = dc.field(default_factory=warning_ranker)
    labels: LabelSource = NO_LABELS
    process_id: int = dc.field(default_factory=os.getpid)

    def place(
        self, entry: Pending, group_id: str, *, cached: bool
    ) -> Running | PlacementFailure:
        """Start a held launch child for a request and move it into a scope.

        The child waits at its barrier until :meth:`release`, so nothing of
        the compiler runs outside the scope.

        Parameters
        ----------
        entry : Pending
            The admitted request; its descriptors pass to the child.
        group_id : str
            The admission group identifier.
        cached : bool
            Whether to compose the compiler with the cache backend.

        Returns
        -------
        Running | PlacementFailure
            The placed group, or a bounded refusal when the child, scope or
            strict custody could not be established. Any held child is already
            abandoned when a refusal is returned.

        Raises
        ------
        RuntimeError
            If called before the supervisor has passed its restart barrier.
        """
        if self.slice_dir is None:
            msg = "groups cannot be placed before the supervisor has started"
            raise RuntimeError(msg)
        entry.stamp_placement(group_id, self.clock, self.wall_clock)
        command = compose_launch(self.labels, self.backend, entry, cached=cached)
        entry.is_request_labelled = command.is_labelled
        spec = self.launch_spec(entry, command)
        try:
            child = launch.spawn_held(spec)
        except OSError as error:
            # The request's descriptors stay with it and close when the
            # caller refuses it.
            entry.exec_error = launch.spawn_failure(spec, error)
            with contextlib.suppress(OSError):
                log(f"group {group_id}: {entry.exec_error}", priority=Priority.ERR)
            self.labels.discard(group_id)
            return PlacementFailure(entry.exec_error or "launch could not start")
        fds, entry.fds = entry.fds, []
        control_fd, entry.control_fd = entry.control_fd, None
        unit = scope_unit(group_id, self.process_id)
        try:
            placement_failure = self._place_in_scope(child, unit)
            if placement_failure is None:
                placement_failure = self._arm_scope(
                    entry, self.slice_dir / unit, control_fd
                )
        finally:
            if control_fd is not None:
                fds.append(control_fd)
            close_all(fds)
        if placement_failure is not None:
            self.labels.discard(group_id)
            entry.exec_error = child.abandon()
            # The caller records a bounded span even if this journal write fails.
            with contextlib.suppress(OSError):
                log(
                    f"group {group_id}: {placement_failure.message}"
                    + (f"; {entry.exec_error}" if entry.exec_error else ""),
                    priority=Priority.ERR,
                )
            return placement_failure
        # Rank the child while it waits at its barrier, so the compiler and
        # whatever it forks inherit the score. A refusal must not cost the build
        # its compile: the ranker reports it, so the flag is not branched on.
        self.oom_ranker.rank(
            child.pid, self.settings.compiler_oom_score_adj, group_id=group_id
        )
        running = Running(group_id, entry.request_id, self.slice_dir / unit, child)
        self.running[group_id] = running
        return running

    def abandon_held(self, running: Running) -> None:
        """Stop an unreleased child before accounting for a failed launch.

        Parameters
        ----------
        running : Running
            Placed child whose admission reply could not reach its requester.
        """
        running.exec_error = running.child.abandon()
        self.running.pop(running.group_id, None)
        self.labels.discard(running.group_id)
        if running.exec_error:
            with contextlib.suppress(OSError):
                log(
                    f"group {running.group_id}: {running.exec_error}",
                    priority=Priority.ERR,
                )

    def release(self, running: Running) -> bool:
        """Watch setup before releasing a child that is already in its scope.

        Parameters
        ----------
        running : Running
            A group returned by :meth:`place`.

        Returns
        -------
        bool
            Whether the barrier was released; failures abandon the child.
        """
        errors = running.child.errors
        watched = False
        try:
            if errors is not None:
                self.selector.register(
                    errors, selectors.EVENT_READ, ("errors", running.group_id)
                )
                watched = True
            running.child.release()
        except (OSError, ValueError, KeyError) as error:
            if watched and errors is not None:
                with contextlib.suppress(KeyError, ValueError):
                    self.selector.unregister(errors)
            running.exec_error = running.child.abandon()
            self.running.pop(running.group_id, None)
            self.labels.discard(running.group_id)
            detail = f"; {running.exec_error}" if running.exec_error else ""
            with contextlib.suppress(OSError):
                log(
                    f"group {running.group_id}: launch release failed: "
                    f"{type(error).__name__}{detail}",
                    priority=Priority.ERR,
                )
            # supervisor_placement records launch_release on the bounded span.
            return False
        return True

    def exec_outcome(self, group_id: str) -> tuple[int, str] | None:
        """Read whether a released child managed to execute its compiler.

        Parameters
        ----------
        group_id : str
            The group whose error pipe is readable or whose leader ended.

        Returns
        -------
        tuple[int, str] | None
            The request and the reason its compiler failed to start, or
            ``None`` when it started or the outcome was already read.
        """
        return group_exec.exec_outcome(self, group_id)

    def reap(self) -> list[tuple[Running, Exit]]:
        """Collect every group leader that has ended.

        Returns
        -------
        list[tuple[Running, Exit]]
            Each ended leader's group and exit.
        """
        ended = []
        for running in list(self.running.values()):
            status = running.child.reap()
            if status is not None:
                code, signal_number = launch.exit_of(status)
                ended.append((running, Exit(code, signal_number)))
        return ended

    def terminate(self, group_id: str) -> None:
        """Send ``SIGTERM`` to a group and schedule escalation to ``SIGKILL``.

        Parameters
        ----------
        group_id : str
            The group to terminate.
        """
        group_drain.terminate(self, group_id)

    def advance(self, draining: cabc.Container[str]) -> list[str]:
        """Escalate overdue terminations and find emptied draining scopes.

        Parameters
        ----------
        draining : Container[str]
            Groups admission is waiting to see empty.

        Returns
        -------
        list[str]
            Draining groups whose scopes have no processes left.
        """
        return group_drain.advance(self, draining)

    def remove(self, group_id: str) -> None:
        """Forget an emptied group and close what its launch child left.

        Parameters
        ----------
        group_id : str
            The emptied group.
        """
        self.running.pop(group_id).child.close()

    @staticmethod
    def launch_spec(entry: Pending, command: LaunchCommand) -> launch.LaunchSpec:
        """Build a launch spec from the composed command.

        Returns
        -------
        launch.LaunchSpec
            Child configuration.
        """
        return build_launch_spec(entry, command)

    def cache_notice(self, entry: Pending, *, cached: bool) -> str:
        """Return the cache fallback notice.

        Returns
        -------
        str
            Notice, or empty string.
        """
        cache_mode = self.settings.cache_mode
        return cache_notice(cache_mode, self.backend, entry, cached=cached)

    def _place_in_scope(
        self, child: launch.HeldChild, unit: str
    ) -> PlacementFailure | None:
        """Move a held child into a scope and confirm membership.

        Returns
        -------
        PlacementFailure | None
            Failure, or ``None`` when the child joined.
        """
        message = group_drain.place_in_scope(self, child, unit)
        return PlacementFailure(message) if message is not None else None

    @staticmethod
    def _arm_scope(
        entry: Pending, scope: Path, control_fd: int | None
    ) -> PlacementFailure | None:
        """Convert a typed custody refusal into placement failure.

        Returns
        -------
        PlacementFailure | None
            Refusal, or ``None`` after ordinary or successful custody.
        """
        refusal = arm_request_custody(entry, scope, control_fd)
        if refusal is None:
            return None
        return PlacementFailure(refusal.message, refusal.value)


def arm_request_custody(
    entry: Pending, scope: Path, control_fd: int | None
) -> CustodyRefusal | None:
    """Arm strict custody through the module's replaceable arm port.

    Returns
    -------
    CustodyRefusal | None
        Refusal, or ``None`` for ordinary or acknowledged custody.
    """
    return _arm_request_custody(entry, scope, control_fd, arm=arm_custody)

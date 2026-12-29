"""Place held children for ``Groups.place`` and report typed outcomes.

Groups.place delegates spawning, scope placement, descriptor closure,
child abandonment and OOM ranking here. It requests strict custody through
``lease_custody.arm_request_custody``, which delegates the control-frame exchange
to :mod:`buildlimits.lease_custody_transport`. ``Groups`` retains label, logging
and registry updates through explicit ``PendingPlacementUpdates``.

Wait at most five seconds for scope membership before acknowledging custody
and allowing the held child to execute.
"""

import collections.abc as cabc
import dataclasses as dc
import enum
import typing as typ
from pathlib import Path

from buildlimits import cgroups, launch, lease_custody
from buildlimits.descriptors import close_all
from buildlimits.lease_custody import CustodyRefusal
from buildlimits.systemd import SystemdError

if typ.TYPE_CHECKING:
    from buildlimits.oom_rank import OomRanker
    from buildlimits.pending_request import Pending
    from buildlimits.systemd import UserManager

SCOPE_MOVE_TIMEOUT = 5.0
type MembershipWait = cabc.Callable[[int, str, float], bool]
type CustodyArm = cabc.Callable[[Path, int], CustodyRefusal | None]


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


class ScopeRefusal(enum.Enum):
    """The manager could not place the held child in its compiler scope."""

    FAILED = enum.auto()


@dc.dataclass(frozen=True, slots=True)
class PlacementFailure:
    """A bounded refusal returned when a group could not be placed."""

    message: str
    refusal: ScopeRefusal | CustodyRefusal = ScopeRefusal.FAILED


@dc.dataclass(frozen=True, slots=True)
class ScopePlacementFailure:
    """A bounded diagnostic from scope creation or membership confirmation."""

    message: str


@dc.dataclass(frozen=True, slots=True)
class ScopePlacementTarget:
    """The held child and unit that the membership probe must confirm."""

    child: launch.HeldChild
    unit: str


@dc.dataclass(frozen=True, slots=True)
class PlacementRequest:
    """Read-only inputs for placing one admitted request.

    Attributes
    ----------
    entry : Pending
        Request state read for its strict lease role and descriptors.
    spec : launch.LaunchSpec
        The already composed launch child.
    group_id : str
        The admission group identifier.
    unit : str
        The transient scope unit name.
    scope_dir : Path
        The transient scope's cgroup directory.
    """

    entry: Pending
    spec: launch.LaunchSpec
    group_id: str
    unit: str
    scope_dir: Path


@dc.dataclass(frozen=True, slots=True)
class PlacementPorts:
    """Narrow system and custody dependencies used during placement.

    Attributes
    ----------
    manager : UserManager
        Creates the transient scope.
    compilers_slice : str
        Parent slice used to create the scope.
    membership_wait : MembershipWait
        Confirms scope membership, bounded by the placement unit.
    custody_arm : CustodyArm
        Arms strict custody after membership is confirmed.
    oom_ranker : OomRanker
        Raises the held child's score before releasing its barrier.
    compiler_oom_score_adj : int
        Requested child score.
    spawn : Callable[[LaunchSpec], HeldChild]
        Held-child creation supplied by the group adapter.
    """

    manager: UserManager
    compilers_slice: str
    membership_wait: MembershipWait
    custody_arm: CustodyArm
    oom_ranker: OomRanker
    compiler_oom_score_adj: int
    spawn: cabc.Callable[[launch.LaunchSpec], launch.HeldChild]


@dc.dataclass(frozen=True, slots=True)
class PendingPlacementUpdates:
    """Explicit request-side state changes caused by placement.

    Attributes
    ----------
    transferred_descriptors : bool
        Whether a child was spawned and descriptor ownership moved to placement.
    updates_exec_error : bool
        Whether placement produced a new execution diagnostic value.
    exec_error : str | None
        The bounded diagnostic, when an update is required.
    """

    transferred_descriptors: bool
    updates_exec_error: bool
    exec_error: str | None = None


@dc.dataclass(frozen=True, slots=True)
class PlacementResult:
    """Outcome and explicit request-state updates from placement."""

    outcome: Running | PlacementFailure
    updates: PendingPlacementUpdates


def place_in_scope(
    manager: UserManager,
    compilers_slice: str,
    target: ScopePlacementTarget,
    membership_wait: MembershipWait = cgroups.wait_for_membership,
) -> ScopePlacementFailure | None:
    """Create a scope and wait up to five seconds for its child to join.

    Parameters
    ----------
    manager : UserManager
        User manager used to create the scope.
    compilers_slice : str
        Parent slice for the new scope.
    target : ScopePlacementTarget
        Held launch child and scope unit whose membership must be confirmed.
    membership_wait : MembershipWait
        Membership probe, given the five-second maximum wait.

    Returns
    -------
    ScopePlacementFailure | None
        A typed creation or membership failure, or ``None`` after the child joins.

    Examples
    --------
    A membership probe that confirms the child produces no failure::

        result = place_in_scope(manager, compilers_slice, target, wait_for_join)
        assert result is None
    """
    try:
        manager.start_scope(target.unit, target.child.pid, compilers_slice)
        joined = membership_wait(target.child.pid, target.unit, SCOPE_MOVE_TIMEOUT)
    except (SystemdError, OSError) as error:
        return ScopePlacementFailure(str(error))
    if not joined:
        return ScopePlacementFailure(f"the launch child did not join {target.unit}")
    return None


def place(request: PlacementRequest, ports: PlacementPorts) -> PlacementResult:
    """Spawn, scope, arm and rank a child without mutating its Pending request.

    The result reports descriptor ownership and execution-diagnostic changes;
    the caller applies those changes through its named request-update helper.

    Returns
    -------
    PlacementResult
        The running group or bounded failure, plus request-state updates.

    Examples
    --------
    A successful placement returns a running group::

        result = place(request, ports)
        assert isinstance(result.outcome, Running)
    """
    try:
        child = ports.spawn(request.spec)
    except OSError as error:
        return _spawn_failure_result(request, error)
    return _place_spawned(request, ports, child)


def _spawn_failure_result(request: PlacementRequest, error: OSError) -> PlacementResult:
    """Return the bounded outcome when a launch child cannot be spawned.

    Returns
    -------
    PlacementResult
        Spawn failure with the original descriptor owner.

    Examples
    --------
    A fork error leaves request descriptors with their existing owner::

        result = _spawn_failure_result(request, error)
        assert not result.updates.transferred_descriptors
    """
    exec_error = launch.spawn_failure(request.spec, error)
    return PlacementResult(
        PlacementFailure(exec_error or "launch could not start"),
        PendingPlacementUpdates(
            transferred_descriptors=False,
            updates_exec_error=True,
            exec_error=exec_error,
        ),
    )


def _place_spawned(
    request: PlacementRequest, ports: PlacementPorts, child: launch.HeldChild
) -> PlacementResult:
    """Finish placement for a child that is held at its launch barrier.

    Returns
    -------
    PlacementResult
        Placement outcome after closing all transferred rights.

    Examples
    --------
    A scope or custody refusal returns an outcome after abandoning the child::

        result = _place_spawned(request, ports, child)
        assert isinstance(result.outcome, (Running, PlacementFailure))
    """
    entry = request.entry
    received_fds = tuple(entry.fds)
    control_fd = entry.control_fd
    try:
        failure = _place_scope_and_arm_custody(request, ports, child, control_fd)
    finally:
        close_all(received_fds)
        if control_fd is not None:
            close_all((control_fd,))

    if failure is not None:
        return _abandoned_result(failure, child.abandon())
    ports.oom_ranker.rank(
        child.pid,
        ports.compiler_oom_score_adj,
        group_id=request.group_id,
    )
    return _running_result(request, child)


def _place_scope_and_arm_custody(
    request: PlacementRequest,
    ports: PlacementPorts,
    child: launch.HeldChild,
    control_fd: int | None,
) -> PlacementFailure | None:
    """Start the scope, then send the custody frame and report a refusal.

    Returns
    -------
    PlacementFailure | None
        The first failed step, or ``None`` once both steps succeed.

    Examples
    --------
    A rejected membership probe returns a scope-placement failure::

        failure = _place_scope_and_arm_custody(
            request, ports, child, control_fd
        )
        assert failure is None or isinstance(failure, PlacementFailure)
    """
    scope_failure = place_in_scope(
        ports.manager,
        ports.compilers_slice,
        ScopePlacementTarget(child, request.unit),
        ports.membership_wait,
    )
    if scope_failure is not None:
        return PlacementFailure(scope_failure.message)
    refusal = lease_custody.arm_request_custody(
        request.scope_dir,
        control_fd,
        strict=request.entry.request.leased,
        arm=ports.custody_arm,
    )
    if refusal is None:
        return None
    return PlacementFailure(refusal.message, refusal)


def _abandoned_result(
    failure: PlacementFailure, exec_error: str | None
) -> PlacementResult:
    """Build a refusal result from an already abandoned child.

    Returns
    -------
    PlacementResult
        Refusal and the abandoned child's execution diagnostics.

    Examples
    --------
    An unarmed child carries its bounded cleanup diagnostic::

        result = _abandoned_result(failure, exec_error)
        assert result.updates.updates_exec_error
    """
    return PlacementResult(
        failure,
        PendingPlacementUpdates(
            transferred_descriptors=True,
            updates_exec_error=True,
            exec_error=exec_error,
        ),
    )


def _running_result(
    request: PlacementRequest, child: launch.HeldChild
) -> PlacementResult:
    """Build a running result after the child has been ranked.

    Returns
    -------
    PlacementResult
        Ranked child and the descriptor transfer record.

    Examples
    --------
    A confirmed scope returns a tracked running outcome::

        result = _running_result(request, child)
        assert isinstance(result.outcome, Running)
    """
    running = Running(
        request.group_id,
        request.entry.request_id,
        request.scope_dir,
        child,
    )
    return PlacementResult(
        running,
        PendingPlacementUpdates(
            transferred_descriptors=True,
            updates_exec_error=False,
        ),
    )

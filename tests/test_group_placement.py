"""Exercise held-child scope placement and custody refusal boundaries.

Tests call group_placement through Groups.place with controlled children and
membership observations. Scope errors and typed custody refusals must abandon
the held child before release, retain the refusal identity and avoid recording
a successful running group.
"""

import dataclasses as dc
import os
import selectors
import socket
import typing as typ
from pathlib import Path

import pytest
from groups_helpers import FakeHeldChild as _HeldChild
from groups_helpers import RecordingScopeManager as _Manager
from groups_helpers import placing_groups
from request_helpers import launch_pending

from buildlimits import cgroups, group_placement, launch
from buildlimits.groups import PlacementFailure
from buildlimits.lease_custody_transport import CustodyRefusal

if typ.TYPE_CHECKING:
    from buildlimits.launch import HeldChild
    from buildlimits.systemd import UserManager


def test_scope_placement_reports_a_child_that_did_not_join() -> None:
    """A false membership probe returns the bounded placement diagnostic."""
    manager = _Manager()
    child = _HeldChild()
    waits: list[tuple[int, str, float]] = []

    def wait_for_membership(pid: int, unit: str, timeout: float) -> bool:
        """Record the bounded probe and report that the child stayed outside."""
        waits.append((pid, unit, timeout))
        return False

    failure = group_placement.place_in_scope(
        typ.cast("UserManager", manager),
        "buildlimits-compilers.slice",
        group_placement.ScopePlacementTarget(
            typ.cast("HeldChild", child), "buildlimits-test.scope"
        ),
        wait_for_membership,
    )

    assert failure is not None, "membership failure is typed"
    assert failure.message == (
        "the launch child did not join buildlimits-test.scope"
    ), "the scope-specific diagnostic is preserved"
    assert manager.calls == [
        ("buildlimits-test.scope", child.pid, "buildlimits-compilers.slice")
    ], "the manager receives only the required scope inputs"
    assert waits == [(child.pid, "buildlimits-test.scope", 5.0)], (
        "membership is checked with the documented bound"
    )


def test_groups_abandons_a_child_that_does_not_join_its_scope(
    monkeypatch: pytest.MonkeyPatch,
    selector: selectors.BaseSelector,
    tmp_path: Path,
) -> None:
    """Groups returns a placement failure and abandons an unscoped child."""
    child = _HeldChild()
    monkeypatch.setattr(launch, "spawn_held", lambda _spec: child)
    monkeypatch.setattr(cgroups, "wait_for_membership", lambda *_args: False)
    groups = placing_groups(selector, _Manager(), scope_dir=tmp_path)

    result = groups.place(
        launch_pending(("rustc", "--version"), cacheable=False), "g1", cached=False
    )
    unit = f"buildlimits-{groups.process_id}-g1.scope"

    assert isinstance(result, PlacementFailure), "membership failure is returned"
    assert result.message == f"the launch child did not join {unit}", (
        "the typed placement diagnostic reaches the Groups caller"
    )
    assert child.abandoned, "the launch barrier is closed before return"
    assert not groups.running, "an unscoped child is never tracked as running"


@pytest.mark.parametrize(
    "case",
    [
        CustodyRefusal.TIMED_OUT,
        CustodyRefusal.UNAVAILABLE,
    ],
    ids=["timed-out", "unavailable"],
)
def test_groups_preserves_custody_failure_and_abandons_injected_child(
    monkeypatch: pytest.MonkeyPatch,
    selector: selectors.BaseSelector,
    tmp_path: Path,
    case: CustodyRefusal,
) -> None:
    """A typed custody refusal crosses the placement boundary unchanged."""
    refusal = case
    child = _HeldChild()
    monkeypatch.setattr(launch, "spawn_held", lambda _spec: child)
    monkeypatch.setattr(cgroups, "wait_for_membership", lambda *_args: True)
    groups = placing_groups(
        selector,
        _Manager(),
        scope_dir=tmp_path,
        custody_arm=lambda _scope, _fd: refusal,
    )
    entry = launch_pending(("rustc", "--version"), cacheable=False)
    entry.request = dc.replace(entry.request, leased=True)
    control, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)

    with control, producer:
        control_fd = os.dup(control.fileno())
        entry.control_fd = control_fd
        result = groups.place(entry, "g1", cached=False)

    assert isinstance(result, PlacementFailure), "custody refusal returns a failure"
    assert result.refusal is refusal, "the typed refusal category is preserved"
    assert child.abandoned, "an unacknowledged scope stays behind its barrier"
    assert child.abandon_calls == 1, "the injected child receives one abandon call"
    assert not groups.running, "a refused scope is not tracked as running"
    assert not entry.fds and entry.control_fd is None, (
        "placement reports descriptor transfer back to the request owner"
    )
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(control_fd)

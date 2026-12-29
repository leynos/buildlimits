"""Exercise missing control and failed transports at the cache port boundary.

These cases verify refusal leaves restart exclusion and admission untouched.
"""

import contextlib
from pathlib import Path
from unittest import mock

import pytest
from cache_recovery_machines import machine_for

from buildlimits import (
    bus_properties,
    cache_backends,
    cache_guard,
    kache_guard,
    recovery_reclaim,
    sccache,
    supervisor_polling,
    systemd,
)
from buildlimits.cache_backend import CacheError, DirectCache
from buildlimits.config import SupervisorConfig
from buildlimits.recovery_barrier import RecoveryBarrier
from buildlimits.supervisor import Supervisor, SupervisorPorts


def test_missing_control_leaves_recovery_idle(tmp_path: Path) -> None:
    """An in-scope backend cannot write exclusion or issue detached control."""
    machine, state = machine_for(tmp_path)
    machine.cache = None
    hold = mock.Mock()
    machine.hold_cache = hold
    assert machine.request("manual", 0.0)["blocked"] == "no detached cache", (
        "manual recovery requires detached control"
    )
    assert machine.describe(0.0)["phase"] == "idle", (
        "refusal leaves the transaction idle"
    )
    hold.assert_not_called()
    for action in (machine.require_control, machine.request_stop):
        with pytest.raises(CacheError, match="no detached cache"):
            action()
    assert not state.marker.exists(), "missing control never writes exclusion"


@pytest.mark.parametrize("present", [False, True])
def test_reclaim_without_control_preserves_barrier(
    tmp_path: Path, *, present: bool
) -> None:
    """No selected detached backend means there is no startup recovery to report."""
    path = tmp_path / "hold"
    if present:
        path.touch()
    with mock.patch.object(recovery_reclaim, "_report") as report:
        recovery_reclaim.reclaim_after_accounting(
            barrier=RecoveryBarrier(path), cache=None
        )
    assert path.exists() is present, "no control means no change to the barrier"
    report.assert_not_called()


@pytest.mark.parametrize("verb", ["start", "stop"])
@pytest.mark.parametrize(
    "error_type", [bus_properties.BusQueryError, systemd.SystemdError]
)
def test_control_translates_both_transport_failures(
    tmp_path: Path, verb: str, error_type: type[Exception]
) -> None:
    """The cache port reports both transports and chains the final refusal."""
    manager = mock.Mock(spec=systemd.UserManager)
    manager.control_unit.side_effect = systemd.SystemdError("private refused")
    public = error_type("public refused")
    cache = sccache.ManagedSccache("cache.service", tmp_path / "socket", manager)
    with mock.patch.object(sccache, "control_unit", side_effect=public):
        with pytest.raises(
            CacheError, match=r"private refused.*public refused"
        ) as failure:
            getattr(cache, verb)()
    assert failure.value.__cause__ is public, (
        "preserve the public transport failure as the cause"
    )
    manager.control_unit.assert_called_once_with(verb, "cache.service")


def test_restart_fault_keeps_cache_error_identity(tmp_path: Path) -> None:
    """A cache refusal cannot be attributed to removing the restart marker."""
    error = CacheError("restart refused")
    assert recovery_reclaim.restart_fault(
        error, RecoveryBarrier(tmp_path / "hold")
    ) == str(error), "report the cache refusal without blaming the marker"


def test_guard_refresh_passes_held_scopes(tmp_path: Path) -> None:
    """The selected observer sees precisely the still-admitted scopes."""
    from buildlimits import cache_guard

    refresh = mock.Mock()
    groups = mock.Mock()
    groups.slice_dir = tmp_path / "slice"
    groups.running = {"held": mock.Mock(scope_dir=tmp_path / "held")}
    groups.guard = cache_guard.ContainmentObserver(mock.Mock(), refresh)
    cache_guard.refresh_guard(groups)
    refresh.assert_called_once_with(["held"])
    groups.guard = None
    cache_guard.refresh_guard(groups)
    assert refresh.call_count == 1, "an absent observer causes no query"


def test_observer_adapter_translates_group_identifiers(tmp_path: Path) -> None:
    """Filesystem directories remain within the selected observer's adapter."""
    groups = mock.Mock()
    groups.slice_dir = tmp_path / "slice"
    groups.running = {"held": mock.Mock(scope_dir=tmp_path / "held")}
    strays = mock.Mock()
    strays.observe.return_value = (42,)
    observer = kache_guard.bind_observer(
        strays,
        lambda ids: [groups.running[key].scope_dir for key in ids],
        lambda: groups.slice_dir,
    )
    assert observer.observe(["held"]) == (42,), (
        "forward the adapter observation unchanged"
    )
    observer.refresh(["held"])
    strays.observe.assert_called_once_with(tmp_path / "slice", [tmp_path / "held"])
    strays.refresh.assert_called_once_with(tmp_path / "slice", [tmp_path / "held"])


@pytest.mark.parametrize("mode", ["direct", "kache", "sccache"])
def test_cache_wiring_uses_capabilities(mode: str) -> None:
    """The real supervisor shares the selected control with watch and recovery."""
    with contextlib.closing(
        Supervisor(SupervisorConfig(cache_mode=mode))
    ) as supervisor:
        if mode == "sccache":
            assert supervisor.server.server is supervisor.recovery.cache, (
                "watch and recovery share one selected detached authority"
            )
            assert supervisor.server.server is not None, "cached mode has control"
        else:
            assert supervisor.server.server is None, "scoped work has no control"
            assert supervisor.recovery.cache is None, "scoped work has no recovery"


def test_poll_refreshes_selected_containment_observer(tmp_path: Path) -> None:
    """A due cache poll forwards admitted identities to the selected observer."""
    refresh = mock.Mock()
    selected = cache_guard.ContainmentObserver(mock.Mock(), refresh)
    chosen = cache_backends.Backends(
        composition=DirectCache(),
        guard=lambda _paths, _slice: selected,
        observer_kind="cache",
    )
    with contextlib.closing(
        Supervisor(
            SupervisorConfig(cache_mode="direct"),
            ports=SupervisorPorts(backends=chosen),
        )
    ) as supervisor:
        supervisor.groups.running["held"] = mock.Mock(scope_dir=tmp_path / "held")
        supervisor._next_server_poll = supervisor._next_health_poll = 100.0
        supervisor._next_cache_poll = 0.0
        supervisor_polling.poll_services(supervisor, 0.0)
        refresh.assert_called_once_with(["held"])
        supervisor.groups.running.clear()
        supervisor_polling.poll_services(supervisor, 1.0)
        assert refresh.call_count == 1, "the observer waits for its poll interval"
        supervisor_polling.poll_services(supervisor, 5.0)
        assert refresh.call_args.args == ([],), "a later poll sees retired scopes"

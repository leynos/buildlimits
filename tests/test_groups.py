"""Tests for the operating-system side of admitted groups."""

import dataclasses as dc
import datetime as dt
import os
import selectors
import socket
import typing as typ
from pathlib import Path

import pytest
from groups_helpers import refuse_fork
from request_helpers import compose_spec, launch_pending

from buildlimits import cgroups, launch
from buildlimits import groups as groups_module
from buildlimits.cache_backend import CacheBackend, DirectCache
from buildlimits.cache_modes import is_cache
from buildlimits.config import SupervisorConfig
from buildlimits.groups import Groups, PlacementFailure, Running
from buildlimits.kache import Kache
from buildlimits.sccache import ManagedSccache
from buildlimits.systemd import SystemdError

if typ.TYPE_CHECKING:
    from buildlimits.launch import HeldChild
    from buildlimits.requesters import Pending
    from buildlimits.systemd import UserManager


def _entry(*, cacheable: bool) -> Pending:
    """Build an admitted request for ``rustc``."""
    return launch_pending(("/bin/sccache", "rustc", "-vV"), cacheable=cacheable)


def _pretend_scope_joined(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let placement tests focus on custody without a real scope move."""
    monkeypatch.setattr(
        groups_module.Groups, "_place_in_scope", lambda _self, _child, _unit: None
    )


def _groups(selector: selectors.BaseSelector, cache_mode: str = "sccache") -> Groups:
    """Build groups with a configuration, a backend and no user manager."""
    settings = SupervisorConfig(
        cache_mode=cache_mode,
        sccache_executable="/managed/sccache",
        sccache_socket=Path("/run/user/1/buildlimits/sccache.sock"),
        kache_executable="/managed/kache",
        kache_socket=Path("/run/user/1/buildlimits/kache.sock"),
        kache_cache_dir=Path("/var/cache/kache"),
    )
    # The composition root builds this from the mode; these tests exercise the
    # adapter's argv and environment, so they supply it explicitly.
    match cache_mode:
        case "kache":
            backend: CacheBackend = Kache(
                settings.kache_executable,
                settings.kache_socket,
                settings.kache_cache_dir,
            )
        case _ if is_cache(cache_mode):
            backend = ManagedSccache(
                settings.sccache_unit,
                settings.sccache_socket,
                executable=settings.sccache_executable,
            )
        case _:
            backend = DirectCache()
    return Groups(
        settings,
        typ.cast("UserManager", object()),
        selector,
        lambda: 0.0,
        backend,
    )


def test_an_unavailable_cache_is_announced(selector: selectors.BaseSelector) -> None:
    """A build meant to be cached is told when it compiles without the cache."""
    notice = _groups(selector).cache_notice(_entry(cacheable=True), cached=False)
    assert "compiling without the cache" in notice, notice


@pytest.mark.parametrize(
    ("cache_mode", "cacheable", "cached"),
    [
        ("sccache", True, True),
        ("sccache", False, False),
        ("kache", True, True),
        ("kache", False, False),
        ("direct", True, False),
    ],
)
def test_intended_composition_is_not_announced(
    selector: selectors.BaseSelector, cache_mode: str, cacheable: bool, cached: bool
) -> None:
    """Cached groups, rustdoc and configured direct mode say nothing."""
    notice = _groups(selector, cache_mode).cache_notice(
        _entry(cacheable=cacheable), cached=cached
    )
    assert not notice, notice


def test_a_cached_launch_uses_the_managed_server(
    selector: selectors.BaseSelector,
) -> None:
    """A cached group runs the managed client against the private socket."""
    spec = compose_spec(_groups(selector), _entry(cacheable=True), cached=True)
    assert spec.argv == ("/managed/sccache", "rustc", "-vV"), spec.argv
    assert spec.env["SCCACHE_SERVER_UDS"] == "/run/user/1/buildlimits/sccache.sock", (
        "the client is pointed at the managed server"
    )
    assert spec.env["SCCACHE_IGNORE_SERVER_IO_ERROR"] == "1", (
        "losing the server falls back to compiling in the scope"
    )


def test_an_uncached_launch_drops_the_callers_sccache_layer(
    selector: selectors.BaseSelector,
) -> None:
    """An uncached group runs the bare compiler, never the caller's client."""
    spec = compose_spec(_groups(selector), _entry(cacheable=True), cached=False)
    assert spec.argv == ("rustc", "-vV"), spec.argv
    assert "SCCACHE_SERVER_UDS" not in spec.env, "no server is named"


class _Child:
    """A held launch child that records whether it was abandoned."""

    # Above the kernel's largest ``pid_max`` (2**22), so the real ``/proc`` can
    # never hold it and the OOM ranking of this made-up child fails harmlessly.
    pid = 4_194_305

    def __init__(self) -> None:
        """Start as a live, held child."""
        self.abandoned = False

    def abandon(self) -> None:
        """Record the abandonment."""
        self.abandoned = True


class _BrokenManager:
    """A user manager whose scope creation fails with a given error."""

    def __init__(self, error: Exception) -> None:
        """Remember the error to raise."""
        self.error = error

    def start_scope(self, unit: str, pid: int, slice_unit: str) -> None:
        """Fail to create the scope."""
        del unit, pid, slice_unit
        raise self.error


def _placing_groups(selector: selectors.BaseSelector, manager: object) -> Groups:
    """Build groups that have passed the restart barrier."""
    groups = Groups(
        SupervisorConfig(),
        typ.cast("UserManager", manager),
        selector,
        lambda: 0.0,
    )
    groups.slice_dir = Path("/sys/fs/cgroup/compilers.slice")
    return groups


def test_abandon_held_stops_and_forgets_the_group(
    selector: selectors.BaseSelector,
) -> None:
    """An unreleased child is stopped before its group is forgotten."""
    child = _Child()
    groups = _placing_groups(selector, object())
    running = Running("g1", 1, Path("/scope"), typ.cast("HeldChild", child))
    groups.running["g1"] = running

    groups.abandon_held(running)

    assert child.abandoned, "the held child was stopped"
    assert "g1" not in groups.running, "the abandoned group was forgotten"


class _Manager:
    """A user manager that records the scopes it is asked to create."""

    def __init__(self) -> None:
        """Start with no recorded scopes."""
        self.calls: list[tuple[str, int, str]] = []

    def start_scope(self, unit: str, pid: int, slice_unit: str) -> None:
        """Record one successful scope request."""
        self.calls.append((unit, pid, slice_unit))


def test_placement_captures_the_admission_wall_clock(
    monkeypatch: pytest.MonkeyPatch,
    selector: selectors.BaseSelector,
) -> None:
    """The UTC admission moment is read where admission is decided.

    The clock advances once placement gets past the admission decision, so a
    timestamp read any later would carry the wrong moment and fail here.
    """
    admission_moment = dt.datetime(2026, 10, 24, 12, 30, tzinfo=dt.UTC)
    later_moment = admission_moment + dt.timedelta(minutes=5)
    # Placement advances the wall clock once it gets past the admission
    # decision. A timestamp read any later than that decision carries the
    # release moment instead, and the assertion below catches it.
    clock = [admission_moment]
    manager = _Manager()

    def spawn_after_the_decision(_spec: object) -> _Child:
        """Start the child, then move the wall clock on."""
        clock[0] = later_moment
        return _Child()

    monkeypatch.setattr(launch, "spawn_held", spawn_after_the_decision)
    monkeypatch.setattr(cgroups, "wait_for_membership", lambda *_args: True)
    groups = _placing_groups(selector, manager)
    groups.wall_clock = lambda: clock[0]
    entry = _entry(cacheable=False)

    running = groups.place(entry, "g1", cached=False)

    assert isinstance(running, Running), "the child was placed in its scope"
    assert entry.admitted == pytest.approx(0.0), (
        "the monotonic admission time is unchanged"
    )
    assert entry.admitted_at == admission_moment, (
        "the wall-clock admission time is the decision moment, not the release"
    )
    assert manager.calls, "the manager created the scope"


def test_strict_placement_keeps_control_out_of_compiler_descriptors(
    monkeypatch: pytest.MonkeyPatch,
    selector: selectors.BaseSelector,
    tmp_path: Path,
) -> None:
    """An armed lease retains its named control role outside compiler targets."""
    lease_path = tmp_path / "lease"
    lease_path.touch()
    control, producer = socket.socketpair(type=socket.SOCK_SEQPACKET)
    spawned: list[launch.LaunchSpec] = []
    confirmed: list[tuple[Path, int]] = []

    def spawn(spec: launch.LaunchSpec) -> _Child:
        """Record compiler descriptors and return a held launch child."""
        spawned.append(spec)
        return _Child()

    def arm(scope: Path, control_fd: int) -> None:
        """Record that custody accepted the scope before the barrier opens."""
        confirmed.append((scope, control_fd))

    monkeypatch.setattr(launch, "spawn_held", spawn)
    _pretend_scope_joined(monkeypatch)
    monkeypatch.setattr(groups_module, "arm_custody", arm)
    monkeypatch.setattr(
        groups_module.OomRanker,
        "rank",
        lambda _self, _pid, _score, **_kwargs: None,
    )
    groups = _placing_groups(selector, object())
    groups.slice_dir = tmp_path
    entry = _entry(cacheable=False)
    entry.request = dc.replace(entry.request, fd_targets=(9,), leased=True)

    with control, producer, lease_path.open("rb") as lease:
        compiler_fd = os.dup(lease.fileno())
        control_fd = os.dup(control.fileno())
        entry.fds = [compiler_fd]
        entry.control_fd = control_fd

        running = groups.place(entry, "g1", cached=False)

        assert isinstance(running, Running), (
            "an accepted custody acknowledgement permits placement"
        )
        assert groups.running["g1"] is running, "the armed scope is tracked"
        assert len(spawned) == 1, "one held compiler child is created"
        assert spawned[0].received_fds == (compiler_fd,), (
            "only declared compiler rights reach the launch child"
        )
        assert confirmed == [
            (tmp_path / f"buildlimits-{groups.process_id}-g1.scope", control_fd)
        ], "the separate custody right confirms the placed scope"
        assert not entry.fds and entry.control_fd is None, (
            "placement takes ownership of both roles"
        )
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(compiler_fd)
        with pytest.raises(OSError, match="Bad file descriptor"):
            os.fstat(control_fd)


def test_strict_placement_without_control_returns_a_custody_refusal(
    monkeypatch: pytest.MonkeyPatch,
    selector: selectors.BaseSelector,
    tmp_path: Path,
) -> None:
    """A leased request cannot release its child without the control right."""
    child = _Child()
    monkeypatch.setattr(launch, "spawn_held", lambda _spec: child)
    _pretend_scope_joined(monkeypatch)
    groups = _placing_groups(selector, object())
    groups.slice_dir = tmp_path
    entry = _entry(cacheable=False)
    entry.request = dc.replace(entry.request, leased=True)

    result = groups.place(entry, "g1", cached=False)

    assert isinstance(result, PlacementFailure), (
        "missing custody returns a typed refusal"
    )
    assert result.failure_category == "lease_custody_refused", (
        "the refusal keeps its bounded custody category"
    )
    assert child.abandoned, "the held child is abandoned before placement returns"
    assert not groups.running, "an unarmed scope is not reported as running"


def test_a_child_that_cannot_start_fails_the_launch(
    monkeypatch: pytest.MonkeyPatch,
    selector: selectors.BaseSelector,
) -> None:
    """Resource exhaustion at fork fails the launch instead of escaping."""
    monkeypatch.setattr(launch, "spawn_held", refuse_fork)
    groups = _placing_groups(selector, object())
    result = groups.place(_entry(cacheable=False), "g1", cached=False)
    assert isinstance(result, PlacementFailure), (
        "a launch child that cannot start returns a typed failure"
    )
    assert not groups.running, "a failed launch is not tracked as running"


@pytest.mark.parametrize(
    "error",
    [OSError(24, "Too many open files"), SystemdError("cannot create the scope")],
    ids=["os-error", "systemd-error"],
)
def test_a_scope_that_cannot_be_made_abandons_the_child(
    monkeypatch: pytest.MonkeyPatch, selector: selectors.BaseSelector, error: Exception
) -> None:
    """Any failure to place the child in its scope abandons it."""
    child = _Child()
    monkeypatch.setattr(launch, "spawn_held", lambda _spec: child)
    groups = _placing_groups(selector, _BrokenManager(error))
    result = groups.place(_entry(cacheable=False), "g1", cached=False)
    assert isinstance(result, PlacementFailure), (
        "a child outside its scope returns a typed failure"
    )
    assert child.abandoned, "the held child is abandoned"
    assert not groups.running, "a failed launch is not tracked as running"

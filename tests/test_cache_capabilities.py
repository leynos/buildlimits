"""Exercise cache control and containment without a service manager.

The remote test adapter extends ``DirectCache`` to exercise the ``CacheBackend``
port, startup accounting and restart barriers. A selected containment
observer supplies stray-process status independently of the display mode.
The import checks keep concrete sccache and kache adapters out of policy.
"""

import ast
import contextlib
import dataclasses as dc
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from cache_unit_fake import FakeClock

from buildlimits import (
    cache_backend,
    cache_backends,
    cache_guard,
    cache_quiesce,
    drain_guidance,
    recovery_starvation,
    status,
    status_render,
)
from buildlimits.config import SupervisorConfig
from buildlimits.effects import Launch, ReturnToken
from buildlimits.recovery_barrier import RecoveryBarrier
from buildlimits.supervisor import Supervisor, SupervisorPorts

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@dc.dataclass
class RemoteCache(cache_backend.DirectCache):
    """A detached test service with independent restart and accounting."""

    enabled: bool = True
    in_scope_work: bool = False
    name: str = "remote"
    stopped: bool = False
    accounted: bool = False
    restarts: int = 0
    restart_barrier: Path | None = None
    load: int = 0
    reachable: bool = True
    broken: bool = False
    refuse_stop: bool = False

    @property
    def restart_identity(self) -> str | None:
        """Identify the marker enforced by this test authority.

        Returns
        -------
        str | None
            The configured restart marker identity.
        """
        return cache_backends.barrier_identity(self.restart_barrier)

    def compose(
        self, argv: tuple[str, ...], env: cabc.Mapping[str, str]
    ) -> tuple[tuple[str, ...], dict[str, str]]:
        """Route the compiler through the alternate client."""
        return (self.name, *argv), dict(env)

    def is_reachable(self) -> bool:
        """Check the test endpoint."""
        return self.reachable and not self.stopped

    def simulate_watchdog_restart(self) -> None:
        """Model a watchdog obeying the same marker as explicit starts."""
        with contextlib.suppress(cache_backend.CacheError):
            self.accounted |= self.accounted_drain() == 0
        if self.restart_barrier is not None and not self.restart_barrier.exists():
            self.stopped = False

    def start(self) -> None:
        """Accept work again."""
        assert self.restart_barrier and not self.restart_barrier.exists(), (
            "barrier must retire"
        )
        assert self.accounted, "a restart must follow strict accounting"
        self.stopped = False
        self.restarts += 1

    def stop(self) -> None:
        """Close the service to new work."""
        if self.refuse_stop:
            msg = "remote refused stop"
            raise cache_backend.CacheError(msg)
        self.stopped = True

    def accounted_drain(self) -> int:
        """Report an empty service only after the stop."""
        if not self.stopped:
            msg = "still accepting work"
            raise cache_backend.LiveCacheWorkError(msg)
        if self.broken:
            msg = "accounting unavailable"
            raise cache_backend.CacheError(msg)
        return self.load

    def drain_observation(self) -> cache_backend.DrainObservation:
        """Report observed load or fail without claiming an empty service."""
        if self.broken:
            msg = "remote unreadable"
            raise cache_backend.CacheError(msg)
        if self.stopped and self.load:
            msg = "remote queue still holds work"
            raise cache_backend.StoppedPopulatedCacheError(msg)
        return cache_backend.DrainObservation(
            self.load, is_verified_empty=self.stopped and not self.load
        )


def test_control_follows_selection_even_with_a_direct_display_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No product name or unit is required to stop, account and resume."""
    remote = RemoteCache(restart_barrier=tmp_path / "hold")
    with _selected(monkeypatch, tmp_path, remote) as supervisor:
        supervisor.server.refresh_cache_mode()
        assert supervisor.admission.cache_detached, (
            "the remote service outlives its group"
        )
        assert supervisor.server.cache_allowed(), (
            "healthy service must allow composition"
        )
        recovery = supervisor.recovery
        assert not recovery.request("manual", 0.0)["blocked"], (
            "control must allow manual recovery"
        )
        for instant in range(5):
            remote.simulate_watchdog_restart()
            recovery.tick(float(instant))
        assert remote.restarts == 1 and not remote.stopped, (
            "restart requires strict accounting"
        )
        assert not (tmp_path / "hold").exists(), (
            "successful recovery must retire the barrier"
        )


def test_detached_composition_requires_its_own_control() -> None:
    """Neither missing control nor another service proves safe accounting."""
    remote = RemoteCache()
    for control in (None, RemoteCache()):
        with pytest.raises(ValueError, match="control port"):
            cache_backends.Backends(remote, control)


@pytest.mark.parametrize(
    "module",
    [
        "cache_recovery",
        "cache_quiesce",
        "recovery_abandon",
        "recovery_account",
        "recovery_reclaim",
        "recovery_stop",
        "server_watch",
        "supervisor_wiring",
        "cache_guard",
        "status",
        "recovery_guidance",
        "recovery_outlook",
        "recovery_starvation",
        "drain_guidance",
        "groups",
        "supervisor",
    ],
)
def test_cache_policies_do_not_import_concrete_adapters(module: str) -> None:
    """The composition root alone can wire a concrete cache adapter."""
    source = Path(cache_backends.__file__).with_name(f"{module}.py")
    forbidden = {"sccache", "kache", "kache_guard"}
    # Compiler placement and supervisor composition still need the host manager.
    if module != "supervisor":
        forbidden.add("systemd")
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[-1] not in forbidden, (
                "policy imports a concrete module"
            )
        if isinstance(node, ast.Import | ast.ImportFrom):
            assert not forbidden.intersection(
                alias.name.split(".")[-1] for alias in node.names
            ), "policy imports a concrete adapter"


@contextlib.contextmanager
def _selected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, remote: RemoteCache
) -> cabc.Generator[Supervisor]:
    """Select the remote service without contacting a user manager."""
    selected = cache_backends.Backends(remote, remote)
    settings = SupervisorConfig(cache_mode="direct", recovery_marker=tmp_path / "hold")
    with contextlib.closing(
        Supervisor(settings, ports=SupervisorPorts(backends=selected))
    ) as supervisor:
        yield supervisor


def test_reject_different_restart_barrier(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A watchdog watching the wrong marker cannot exclude a restart."""
    remote = RemoteCache(restart_barrier=tmp_path / "other")
    assert remote.restart_identity != cache_backends.barrier_identity(
        tmp_path / "hold"
    ), "distinct restart authorities must not share an identity"
    with (
        pytest.raises(ValueError, match="restart barrier"),
        _selected(monkeypatch, tmp_path, remote),
    ):
        pass  # Entering the context alone must reject the barrier.


@pytest.mark.parametrize("fault", ["nonzero", "unreadable", "stop", "false", "float"])
def test_accounting_fault_keeps_barrier(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fault: str
) -> None:
    """Neither an unverified count nor a failed step authorizes restart."""
    marker = tmp_path / "hold"
    remote = RemoteCache(
        restart_barrier=marker,
        load=typ.cast(
            "int", {"nonzero": 1, "false": False, "float": 0.0}.get(fault, 0)
        ),
        broken=fault == "unreadable",
        refuse_stop=fault == "stop",
    )
    with _selected(monkeypatch, tmp_path, remote) as supervisor:
        recovery = supervisor.recovery
        recovery.request("manual", 0.0)
        for instant in range(5):
            remote.simulate_watchdog_restart()
            recovery.tick(float(instant))
        assert marker.exists() and not remote.restarts, (
            "failed recovery keeps exclusion"
        )
        if not remote.refuse_stop:
            assert remote.stopped, "the watchdog must not reopen during accounting"
        with pytest.raises(cache_backend.StartupAccountingError):
            supervisor.server.drain_orphans()


@pytest.mark.parametrize("load", [1, False, 0.0])
def test_nonzero_quiescence_cannot_succeed(tmp_path: Path, load: object) -> None:
    """A live service must prove an empty stop before quiescence succeeds."""
    marker = tmp_path / "hold"
    remote = RemoteCache(restart_barrier=marker, load=typ.cast("int", load))
    with pytest.raises(cache_backend.StartupAccountingError):
        cache_quiesce.quiesce_live_cache(
            remote, RecoveryBarrier(marker), FakeClock().timing(), timeout=0.1
        )
    assert marker.exists(), "unaccounted work requires the barrier"


def test_alternate_admission_and_drain(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fallback and a retained detached grant both use the selected service."""
    remote = RemoteCache(restart_barrier=tmp_path / "hold", reachable=False)
    with _selected(monkeypatch, tmp_path, remote) as supervisor:
        watch = supervisor.server
        ledger = supervisor.admission
        watch.refresh_cache_mode()
        assert not ledger.cached, "unreachable service cannot compose"
        remote.reachable = True
        watch.refresh_cache_mode()
        ledger.submit(1, cacheable=True)
        assert ledger.token_arrived(b"x") == [Launch(1, "g1", cached=True)], (
            "cached launch"
        )
        assert supervisor.backend.compose(("rustc",), {})[0] == ("remote", "rustc"), (
            "alternate client"
        )
        ledger.group_emptied("g1")
        remote.broken = True
        assert not watch.release_drained_tokens(), "unknown load retains the grant"
        kind = watch.drain_fault_kind
        assert kind is not None, "control fault is visible"
        refusal = recovery_starvation.refusal(kind)
        assert refusal and "cache state is unreadable" in refusal, (
            "restore access to unreadable state"
        )
        assert "sccache" not in drain_guidance.MANDATORY_ACTIONS[kind], (
            "avoid product guesses"
        )
        remote.broken = False
        remote.load = 1
        assert not watch.release_drained_tokens(), "visible work still needs its grant"
        _recover_retained(supervisor, remote, tmp_path / "hold")


def _recover_retained(
    supervisor: Supervisor, remote: RemoteCache, marker: Path
) -> None:
    """Drive a refused stop through retry and a stopped but non-empty queue."""
    recovery = supervisor.recovery
    watch = supervisor.server
    remote.refuse_stop = True
    assert not recovery.request("manual", 0.0)["blocked"], "the service is readable"
    remote.simulate_watchdog_restart()
    recovery.tick(0.0)
    remote.simulate_watchdog_restart()
    recovery.tick(1.0)
    assert marker.exists() and not remote.stopped, "a refused stop keeps exclusion"
    assert supervisor.admission.groups["g1"].token == b"x", (
        "failed stop retains the grant"
    )

    remote.refuse_stop = False
    remote.simulate_watchdog_restart()
    recovery.tick(61.0)
    assert remote.stopped, "the retry must stop the service"
    assert not watch.release_drained_tokens(), "stopped work still owns the grant"
    kind = watch.drain_fault_kind
    assert kind == "stopped_populated", "distinguish queue backlog"
    remote.simulate_watchdog_restart()
    recovery.tick(62.0)
    assert marker.exists() and not remote.restarts, (
        "accounting waits behind the barrier"
    )
    assert supervisor.admission.counts().server_drain == 1, (
        "outstanding work remains covered"
    )
    advice = drain_guidance.MANDATORY_ACTIONS[kind]
    assert "backend verifies completion" in advice, (
        "retained work requires completion proof"
    )
    assert "control group" not in advice, "no local service implementation is implied"

    remote.load = 0
    assert watch.release_drained_tokens() == [ReturnToken(b"x")], (
        "verified empty releases once"
    )
    assert not watch.release_drained_tokens(), (
        "a second poll cannot duplicate the grant"
    )
    remote.simulate_watchdog_restart()
    with mock.patch.object(
        remote, "accounted_drain", wraps=remote.accounted_drain
    ) as proof:
        recovery.tick(63.0)
        proof.assert_called_once_with()
    assert marker.exists(), "proof precedes barrier retirement"
    remote.simulate_watchdog_restart()
    recovery.tick(64.0)
    assert remote.restarts == 1 and not marker.exists(), "restart after accounting"


def test_stray_status_follows_selected_observer(tmp_path: Path) -> None:
    """Only the kache observer may populate its legacy process list."""
    settings = SupervisorConfig(cache_mode="kache", kache_socket=tmp_path / "sock")
    with contextlib.closing(Supervisor(settings)) as supervisor:
        groups = supervisor.groups
        assert groups.guard is not None, "kache selects its containment observer"
        assert groups.observer_kind == "kache", "wiring preserves the backend identity"
        groups.guard = dc.replace(groups.guard, observe=lambda *_args: (4242,))
        legacy = status.describe(supervisor)
        assert legacy["stray_kache_processes"] == [4242], "retain the kache field"
        assert (
            "stray kache process outside admitted scopes: 4242"
            in status_render.render(legacy)
        ), "retain the kache warning"

        groups.observer_kind = "cache"
        groups.guard = cache_guard.ContainmentObserver(
            lambda *_args: (5252,), lambda *_args: None
        )
        alternate = status.describe(supervisor)
        assert alternate["stray_kache_processes"] == [], (
            "avoid attributing other processes to kache"
        )
        assert alternate["stray_cache_processes"] == [5252], "report uncovered work"
        assert (
            "stray cache process outside admitted scopes: 5252"
            in status_render.render(alternate)
        ), "use a neutral warning"


def test_startup_accounting_query_preserves_fake_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The watch checks accounting without borrowing the watchdog command."""
    remote = RemoteCache(restart_barrier=tmp_path / "hold", stopped=True)
    with _selected(monkeypatch, tmp_path, remote) as supervisor:
        supervisor.server.drain_orphans()
        assert not remote.accounted, "startup sampling preserves watchdog state"
        assert not remote.restarts, "the startup proof cannot restart the service"

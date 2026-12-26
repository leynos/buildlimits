"""Contract checks for control ports independent of any service manager."""

import ast
import contextlib
import dataclasses as dc
from pathlib import Path

import pytest

from buildlimits import cache_backends
from buildlimits.cache_backend import CacheError, DirectCache, DrainObservation
from buildlimits.config import SupervisorConfig
from buildlimits.supervisor import Supervisor


@dc.dataclass
class RemoteCache(DirectCache):
    """An always reachable test service with no unit or manager."""

    enabled: bool = True
    in_scope_work: bool = False
    name: str = "remote"
    stopped: bool = False
    accounted: bool = False
    restarts: int = 0

    def start(self) -> None:
        """Accept work again."""
        assert self.accounted, "a restart must follow strict accounting"
        self.stopped = False
        self.restarts += 1

    def stop(self) -> None:
        """Close the service to new work."""
        self.stopped = True

    def accounted_drain(self) -> int:
        """Report an empty service only after the stop."""
        if not self.stopped:
            msg = "still accepting work"
            raise CacheError(msg)
        self.accounted = True
        return 0

    def drain_observation(self) -> DrainObservation:
        """Report no visible work."""
        return DrainObservation(0, is_verified_empty=self.stopped)


def test_control_follows_selection_even_with_a_direct_display_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No product name or unit is required to stop, account and resume."""
    remote = RemoteCache()
    selected = cache_backends.Backends(remote, remote)
    monkeypatch.setattr(cache_backends, "select", lambda *_args: selected)
    settings = SupervisorConfig(cache_mode="direct", recovery_marker=tmp_path / "hold")
    with contextlib.closing(Supervisor(settings)) as supervisor:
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
            recovery.tick(float(instant))
        assert remote.restarts == 1 and not remote.stopped, (
            "restart requires strict accounting"
        )
        assert not settings.recovery_marker.exists(), (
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
    ],
)
def test_cache_policies_do_not_import_concrete_adapters(module: str) -> None:
    """The composition root alone can wire a concrete cache adapter."""
    source = Path(cache_backends.__file__).with_name(f"{module}.py")
    forbidden = {"sccache", "kache", "kache_guard", "systemd"}
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[-1] not in forbidden, (
                "policy imports a concrete module"
            )
        if isinstance(node, ast.Import | ast.ImportFrom):
            assert not forbidden.intersection(
                alias.name.split(".")[-1] for alias in node.names
            ), "policy imports a concrete adapter"

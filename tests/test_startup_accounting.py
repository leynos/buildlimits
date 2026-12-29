"""Admission startup cannot infer completed cache work from an idle live server."""

import typing as typ
from pathlib import PurePosixPath

import pytest
from cache_unit_fake import CacheUnit, FakeClock

from buildlimits import pool_factory, startup
from buildlimits.config import SupervisorConfig
from buildlimits.sccache import SccacheError
from buildlimits.supervisor import Supervisor
from buildlimits.systemd import UserManager

if typ.TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize("backend", ["local", "guildmaster"])
@pytest.mark.parametrize("state", ["active", "activating", "deactivating"])
def test_a_cache_that_will_not_stop_refuses_before_pool_or_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, backend: str
) -> None:
    """A live cache that start-up cannot prove stopped keeps admission closed.

    Start-up stops a live cache itself, so the refusal that remains is the one
    where the stop is accepted but the unit never leaves its live state: the
    potentially detached request is then still uncovered, and no pool opens.
    """
    opened: list[Path] = []
    unit = CacheUnit(
        barrier=tmp_path / "run" / "cache-recovery",
        state=f"MainPID=4242\nControlGroup=\nActiveState={state}\n",
        never_stops=True,
    )

    def pool(path: Path) -> object:
        """Record an unsafe attempt to open admission before previous accounting."""
        opened.append(path)
        msg = "pool must not open before cache accounting"
        raise AssertionError(msg)

    clock = FakeClock()
    monkeypatch.setattr(startup, "drain_slice", lambda *_args: 0)
    monkeypatch.setattr(pool_factory, "TokenPool", pool)
    monkeypatch.setattr(pool_factory, "LocalPool", pool)
    settings = SupervisorConfig(
        pool_backend=backend,
        socket_path=tmp_path / "run" / "supervisor.sock",
        recovery_marker=unit.barrier,
    )
    instance = Supervisor(settings, UserManager(unit.runner), clock.timing())
    try:
        with pytest.raises(SccacheError, match="operator action"):
            instance.start(
                PurePosixPath(
                    "/user.slice/user-1000.slice/user@1000.service/buildlimits.slice/supervisor.service"
                )
            )
        assert not opened, "previous unknown work prevents pool ownership"
        assert instance.listener is None, "no new request can enter admission"
        assert not instance.admission.groups, "refusal creates no compiler token"
        assert unit.jobs == ["stop"], "the cache was asked to stop and never restored"
        assert unit.barrier.exists(), "an unaccounted cache stays behind the barrier"
    finally:
        instance.selector.close()


@pytest.mark.parametrize("sticky", [True, False])
def test_service_distinguishes_operator_accounting_from_retryable_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sticky: bool
) -> None:
    """Unknown previous cache work exits 2; transient startup errors exit 1."""
    from buildlimits import service
    from buildlimits.sccache import StartupAccountingError

    class FailedSupervisor:
        """Expose only the startup boundary; no service or pool is opened."""

        def __init__(self, _settings: SupervisorConfig, *, telemetry: object) -> None:
            """Keep this fault fixture independent of real admission resources."""

        def start(self, _own: PurePosixPath, *, open_pool: object) -> None:
            """Raise the selected deterministic startup failure."""
            assert callable(open_pool), "pool creation is deferred"
            if sticky:
                msg = "operator accounting required"
                raise StartupAccountingError(msg)
            msg = "temporary manager fault"
            raise SccacheError(msg)

        def close(self) -> None:
            """Hold no descriptors, but accept the service's release call."""

    monkeypatch.setattr(service, "Supervisor", FailedSupervisor)
    monkeypatch.setattr(service.cgroups, "own_path", lambda: PurePosixPath("/fixture"))
    settings = SupervisorConfig(socket_path=tmp_path / "supervisor.sock")
    assert service._supervise(settings) == (2 if sticky else 1), (
        "only the unsafe accounting case disables automatic restart"
    )


@pytest.mark.parametrize("backend", ["local", "guildmaster"])
def test_surviving_scope_prevents_fresh_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    """Restart cannot replenish either pool while a surviving scope stays populated."""
    from buildlimits import cgroups

    scope = tmp_path / "surviving.scope"
    clock = FakeClock()
    drain = startup.drain_slice
    monkeypatch.setattr(cgroups, "child_scopes", lambda _path: [scope])
    monkeypatch.setattr(cgroups, "terminate", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cgroups, "is_populated", lambda _path: True)
    monkeypatch.setattr(
        startup,
        "drain_slice",
        lambda path, timeout: drain(path, timeout, clock.timing()),
    )
    instance = Supervisor(
        SupervisorConfig(pool_backend=backend, drain_timeout_seconds=0.1),
        clock=clock.timing(),
    )
    try:
        with pytest.raises(startup.StartupError, match="did not drain"):
            instance.start(
                PurePosixPath(
                    "/user.slice/user-1000.slice/user@1000.service/app.slice/s.service"
                )
            )
        assert instance.pool is None, "no new capacity exists before verified emptiness"
        assert instance.listener is None, "no request enters a replacement supervisor"
    finally:
        instance.selector.close()

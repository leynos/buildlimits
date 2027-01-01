"""Exercise fileless service startup with real local admission resources.

The manager double reports an empty stopped cache. Temporary cgroup and runtime
paths keep restart accounting isolated while service.main constructs and starts
the production supervisor, pool and listener, then serves an orderly stop.
"""

import signal
import subprocess
import typing as typ
from pathlib import Path, PurePosixPath
from unittest import mock

from buildlimits import cgroups, service
from buildlimits.local_pool import LocalPool
from buildlimits.supervisor import Supervisor
from buildlimits.systemd import UserManager

if typ.TYPE_CHECKING:
    import pytest

    from buildlimits.config import SupervisorConfig
    from buildlimits.supervisor import SupervisorTelemetry


def test_fileless_service_starts_and_closes_its_local_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The missing configuration reaches readiness without a Guildmaster device."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(
        cgroups,
        "own_path",
        lambda: PurePosixPath(
            "/user.slice/user-1.slice/user@1.service/app.slice/s.service"
        ),
    )
    monkeypatch.setattr(cgroups, "directory", lambda _path: tmp_path / "cgroup")
    runner = mock.Mock(
        return_value=subprocess.CompletedProcess(
            [], 0, "MainPID=0\nControlGroup=\nActiveState=inactive\n", ""
        )
    )
    manager = UserManager(runner)
    created: list[Supervisor] = []
    pools: list[LocalPool] = []

    def construct(
        settings: SupervisorConfig, *, telemetry: SupervisorTelemetry
    ) -> Supervisor:
        """Build the real supervisor with an isolated manager transport."""
        instance = Supervisor(settings, manager=manager, telemetry=telemetry)
        created.append(instance)
        return instance

    def ready() -> None:
        """Observe real startup resources before requesting an idle stop."""
        instance = created[0]
        assert isinstance(instance.pool, LocalPool), "fileless startup uses local slots"
        pools.append(instance.pool)
        assert instance.listener is not None, "startup exposes its real listener"
        instance.request_graceful_stop()

    monkeypatch.setattr(service, "Supervisor", construct)
    monkeypatch.setattr("buildlimits.supervisor.notify_ready", ready)
    previous = {
        number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        assert service.main(["--config", str(tmp_path / "absent.toml")]) == 0, (
            "fileless startup serves and stops cleanly"
        )
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    assert len(created) == 1, "construct one production supervisor"
    assert not pools[0].budget_is_valid(), "shutdown closes the local pool"
    assert "per supervisor" in capsys.readouterr().err, "announce the local budget"
    assert not (tmp_path / "absent.toml").exists(), "startup does not create config"

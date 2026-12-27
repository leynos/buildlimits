"""Exercise real setup resource observations and installed record refusals.

Temporary files and sockets establish host boundaries without a running manager.
Injected observations model permission failures and character device access.
"""

import importlib.metadata
import os
import socket
import stat
from pathlib import Path
from unittest import mock

import pytest

from buildlimits import setup_cli, setup_contract, setup_scripts


def test_probe_uses_runtime_manager_socket(tmp_path: Path) -> None:
    """The manager socket follows XDG_RUNTIME_DIR, including an isolated root."""
    private = tmp_path / "systemd/private"
    private.parent.mkdir()
    controllers = tmp_path / "controllers"
    controllers.touch()
    with socket.socket(socket.AF_UNIX) as connection:
        connection.bind(str(private))
        probe = setup_cli.host_probe(
            {"XDG_RUNTIME_DIR": str(tmp_path)}, controllers=controllers
        )
        assert probe.has_manager_socket(), "observe the selected private socket"
        assert probe.has_controllers(), "observe the supplied cgroup path"
    private.unlink()
    assert not setup_cli.host_probe(
        {"XDG_RUNTIME_DIR": str(tmp_path)}, controllers=controllers
    ).has_manager_socket(), "an absent manager is unavailable"


@pytest.mark.parametrize("mode", [stat.S_IFREG, stat.S_IFCHR])
@pytest.mark.parametrize("accessible", [False, True])
def test_device_requires_character_kind_and_both_access_modes(
    tmp_path: Path, mode: int, *, accessible: bool
) -> None:
    """Read and write access to the actual character device are both required."""
    calls: list[int] = []

    def access(_path: Path, requested: int) -> bool:
        """Record the access mask without touching a device."""
        calls.append(requested)
        return accessible

    probe = setup_cli.host_probe(
        {"XDG_RUNTIME_DIR": str(tmp_path)},
        observe=lambda _: mode,
        access=access,
    )
    assert probe.device_ready(tmp_path / "guild") == (
        mode == stat.S_IFCHR and accessible
    ), "only an accessible character device can provide slots"
    assert calls == ([os.R_OK | os.W_OK] if mode == stat.S_IFCHR else []), (
        "request both permissions only for a character device"
    )


def test_probe_distinguishes_permission_failure(tmp_path: Path) -> None:
    """An inaccessible resource retains its cause instead of looking absent."""
    denied = mock.Mock(side_effect=PermissionError("permission denied"))

    with pytest.raises(setup_contract.SetupError, match=r"Cannot inspect.*permission"):
        setup_cli.host_probe(
            {"XDG_RUNTIME_DIR": str(tmp_path)}, observe=denied
        ).has_controllers()


@pytest.mark.parametrize("fault", ["missing", "duplicate", "not-executable"])
def test_distribution_refusal_names_the_record_problem(
    tmp_path: Path, fault: str
) -> None:
    """An unusable package record fails before a command is rendered."""
    metadata = tmp_path / "buildlimits-1.dist-info"
    metadata.mkdir()
    names = ["status", "rustc", "rustdoc", "supervisor"]
    records = []
    for name in names:
        command = tmp_path / f"build-limits-{name}"
        command.touch(mode=0o600 if fault == "not-executable" else 0o700)
        records.append(f"{command.name},,")
    if fault == "duplicate":
        records.append(records[-1])
    (metadata / "RECORD").write_text("\n".join(records))
    files = importlib.metadata.PathDistribution(metadata).files
    selected = None if fault == "missing" else files
    expected = {
        "missing": "distribution metadata",
        "duplicate": "ambiguous",
        "not-executable": "non-executable command",
    }[fault]
    with pytest.raises(setup_contract.SetupError, match=expected):
        setup_scripts.installed_scripts(selected, history=False)


def test_missing_distribution_has_actionable_diagnostic(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The command boundary converts metadata lookup failure into setup refusal."""
    from buildlimits import setup_cli

    records = mock.Mock(
        side_effect=importlib.metadata.PackageNotFoundError("buildlimits")
    )
    assert (
        setup_cli.main(["--render"], inputs=setup_cli.system_inputs(records=records))
        == 2
    ), "refuse missing metadata"
    assert "distribution metadata" in capsys.readouterr().err, "explain reinstallation"


def test_host_observations_are_all_deferred(tmp_path: Path) -> None:
    """Constructing a resource probe never reads any filesystem resource."""
    observe = mock.Mock(return_value=stat.S_IFREG)
    probe = setup_cli.host_probe({"XDG_RUNTIME_DIR": str(tmp_path)}, observe=observe)
    observe.assert_not_called()
    assert probe.has_controllers(), "sample controllers only when requested"
    assert observe.call_count == 1, "perform one explicit observation"

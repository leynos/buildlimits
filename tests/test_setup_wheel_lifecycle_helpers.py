"""Activate installed units only in an explicitly disposable virtual machine.

test_setup_wheel owns installation and invokes this helper only after verifying
the generated units. The additional opt-in and root-created guest marker keep
ordinary host-acceptance runs from changing their manager's installed services.
"""

import os
import subprocess
import time
from pathlib import Path
from unittest import mock

import pytest
from harness_units import manager_env

from buildlimits.systemd import run

UNIT = "buildlimits-supervisor.service"


def lifecycle_requested() -> bool:
    """Check the extra opt-in, for example an unset flag keeps apply-only mode.

    Returns
    -------
    bool
        Whether a disposable-guest lifecycle run was explicitly requested.
    """
    return os.getenv("BUILD_LIMITS_SETUP_GUEST_LIFECYCLE") == "1"


def require_disposable_guest(
    marker: Path = Path("/run/buildlimits-disposable-guest"),
) -> None:
    """Refuse activation outside the marked VM, before installing any files."""
    assert marker.is_file(), "guest marker is required"
    assert not marker.is_symlink(), "guest marker must be a regular file"
    assert marker.stat().st_uid == 0, "root must create the guest marker"
    assert (
        marker.read_text(encoding="utf-8").strip() == "buildlimits-setup-acceptance"
    ), "unexpected guest marker"
    result = run(["systemd-detect-virt", "--vm"])
    assert result.returncode == 0, "installed lifecycle requires a disposable VM"


def _manager_result(*arguments: str) -> subprocess.CompletedProcess[str]:
    """Route manager calls over the public bus, e.g. query installed unit state.

    Returns
    -------
    subprocess.CompletedProcess[str]
        Captured manager response, including expected restart refusals.
    """
    return subprocess.run(
        ["systemctl", "--user", *arguments],
        env=manager_env(),
        capture_output=True,
        text=True,
        check=False,
        timeout=210,
    )


def _manager(*arguments: str) -> None:
    """Run one checked manager command, e.g. daemon-reload loads installed units."""
    result = _manager_result(*arguments)
    assert result.returncode == 0, (arguments, result.stdout, result.stderr)


def _ready(scripts: Path) -> None:
    """Wait for installed admission readiness, e.g. after restoring configuration."""
    deadline = time.monotonic() + 30
    while True:
        result = run([str(scripts / "build-limits-status"), "--ready"])
        if result.returncode == 0:
            return
        assert time.monotonic() < deadline, (result.stdout, result.stderr)
        time.sleep(0.1)


def exercise_lifecycle(root: Path, scripts: Path, units: list[Path]) -> None:
    """Check activation and rollback, then remove only the installed files.

    For example, a missing configuration must refuse restart, and restoring
    its saved bytes must restore readiness. An unrelated file survives removal.
    """
    configuration = root / "buildlimits" / "supervisor.toml"
    original = configuration.read_bytes()
    unrelated = configuration.with_name("unrelated-operator-file")
    unrelated.write_text("preserve this file\n", encoding="utf-8")
    saved = configuration.with_name("saved-supervisor.toml")
    _manager("daemon-reload")
    try:
        _manager("enable", "--now", UNIT)
        _ready(scripts)
        fragment = _manager_result("show", UNIT, "-p", "FragmentPath")
        assert str(root / "systemd" / "user" / UNIT) in fragment.stdout, (
            "the manager must use the installed unit"
        )
        _manager("stop", UNIT)
        configuration.rename(saved)
        refused = _manager_result("restart", UNIT)
        assert refused.returncode != 0, (
            "missing required configuration must refuse start"
        )
        assert _manager_result("is-active", UNIT).returncode != 0, (
            "refused restart must leave admission inactive"
        )
        saved.rename(configuration)
        _manager("reset-failed", UNIT)
        _manager("start", UNIT)
        _ready(scripts)
        assert configuration.read_bytes() == original, "rollback restores exact bytes"
    finally:
        _manager("disable", "--now", UNIT)
        if saved.exists():
            saved.rename(configuration)
    for unit in units:
        unit.unlink()
    configuration.unlink()
    _manager("daemon-reload")
    assert unrelated.read_text(encoding="utf-8") == "preserve this file\n", (
        "selective removal must preserve unrelated files"
    )
    assert _manager_result("is-active", UNIT).returncode != 0, (
        "removed installation must stay inactive"
    )


@pytest.mark.parametrize("value", [None, "0", "yes", "1"])
def test_lifecycle_requires_exact_opt_in(
    value: str | None,
) -> None:
    """Host acceptance alone cannot enable installed service activation."""
    flags = {"BUILD_LIMITS_HOST_ACCEPTANCE": "1"}
    if value is not None:
        flags["BUILD_LIMITS_SETUP_GUEST_LIFECYCLE"] = value
    with mock.patch.dict(os.environ, flags, clear=True):
        assert lifecycle_requested() == (value == "1"), flags


def test_lifecycle_refuses_an_unmarked_guest(tmp_path: Path) -> None:
    """A missing marker refuses activation before any manager command."""
    with pytest.raises(AssertionError, match="guest marker is required"):
        require_disposable_guest(tmp_path / "absent")


def test_manager_transport_keeps_runtime_for_installed_status() -> None:
    """Manager transport strips private routing without changing status paths."""
    runtime = {"XDG_RUNTIME_DIR": "/run/user/guest-test"}
    with (
        mock.patch.dict(os.environ, runtime),
        mock.patch.object(subprocess, "run", autospec=True) as command,
    ):
        _manager_result("daemon-reload")
        assert command.call_args.args == (["systemctl", "--user", "daemon-reload"],), (
            command.call_args
        )
        observed = command.call_args.kwargs["env"]
        assert observed == manager_env(), observed
        assert "XDG_RUNTIME_DIR" not in observed, observed
        assert os.environ["XDG_RUNTIME_DIR"] == runtime["XDG_RUNTIME_DIR"], (
            "installed status must retain the supervisor runtime"
        )

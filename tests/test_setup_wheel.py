"""Verify installed wheel units in an opted-in disposable systemd user account.

BUILD_LIMITS_SETUP_WHEEL supplies the distribution. harness_units checks user
manager availability; missing wheel, manager or systemd-analyze skips the test.
The trial requires a fresh external configuration root and installs separately
from checkout imports before applying and verifying the generated units.
"""

import os
import shutil
import sys
from pathlib import Path

import pytest
from harness_units import user_manager_available
from test_setup_wheel_lifecycle_helpers import (
    exercise_lifecycle,
    lifecycle_requested,
    require_disposable_guest,
)

from buildlimits.systemd import run


def _guest_inputs() -> tuple[Path, Path, str]:
    """Check that the wheel trial owns a fresh configuration directory.

    Returns
    -------
    tuple[Path, Path, str]
        The wheel, guest configuration root and systemd verifier path.
    """
    wheel = os.getenv("BUILD_LIMITS_SETUP_WHEEL")
    if not wheel or not user_manager_available():
        pytest.skip("needs a wheel and an opted-in disposable user manager")
    verifier = shutil.which("systemd-analyze")
    if not verifier:
        pytest.skip("needs systemd-analyze")
    archive = Path(wheel).resolve(strict=True)
    root = Path.home() / "wheel-test"
    assert os.getenv("XDG_CONFIG_HOME") == str(root), "use a dedicated manager root"
    assert not root.is_symlink() and not root.exists(), "use a fresh guest account"
    assert not root.resolve().is_relative_to(Path(__file__).resolve().parents[1]), (
        "keep the manager configuration outside the checkout"
    )
    return archive, root, verifier


@pytest.mark.systemd_user
def test_apply_installed_wheel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The installed command writes verifiable units without checkout imports."""
    archive, root, verifier = _guest_inputs()
    lifecycle = lifecycle_requested()
    if lifecycle:
        require_disposable_guest()
    monkeypatch.chdir(tmp_path.resolve(strict=True))
    if "PYTHONPATH" in os.environ:
        monkeypatch.delenv("PYTHONPATH")
    scripts = tmp_path / "installed" / "bin"
    options = (
        ["--sccache", "--history"] if shutil.which("sccache") and not lifecycle else []
    )
    for command in (
        [sys.executable, "-m", "venv", str(scripts.parent)],
        [
            str(scripts / "python"),
            "-m",
            "pip",
            "install",
            "--no-index",
            "--find-links",
            str(archive.parent),
            str(archive),
        ],
        [str(scripts / "build-limits-setup"), "--render", "--slots", "1", *options],
    ):
        result = run(command)
        assert result.returncode == 0, (command, result.stdout, result.stderr)
    assert not root.exists(), "installed preview must leave configuration absent"
    result = run([
        str(scripts / "build-limits-setup"),
        "--apply",
        "--slots",
        "1",
        *options,
    ])
    assert result.returncode == 0, (result.stdout, result.stderr)
    units = sorted((root / "systemd" / "user").glob("buildlimits*"))
    expected = {
        "buildlimits-compilers.slice",
        "buildlimits.slice",
        "buildlimits-supervisor.service",
    }
    if options:
        expected.update({
            "buildlimits-sccache.service",
            "buildlimits-outcome-archive.service",
            "buildlimits-outcome-archive.timer",
        })
    assert {unit.name for unit in units} == expected, "install the selected units"
    result = run([verifier, "--user", "verify", *map(str, units)])
    assert result.returncode == 0, result.stderr

    if lifecycle:
        exercise_lifecycle(root, scripts, units)

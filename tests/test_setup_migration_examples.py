"""Protect the published standalone migration command sequence.

Load the marked examples in docs/migrating-to-0.3.0.md and exercise preview,
apply and activation ordering with isolated setup probes and command parsing.
The real user manager remains untouched by these example tests.
"""

import shlex
import typing as typ

from test_setup_cli import _expect_setup, _inject_host
from test_users_guide_examples import GUIDE, _marked_example

from buildlimits import config

if typ.TYPE_CHECKING:
    from pathlib import Path

    import pytest


def test_standalone_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Preview and apply the documented commands before handing over to systemd."""
    guide = GUIDE.with_name("migrating-to-0.3.0.md")
    preview = _marked_example("buildlimits-standalone-preview", "bash", guide=guide)
    apply = _marked_example("buildlimits-standalone-apply", "bash", guide=guide)
    assert guide.read_text(encoding="utf-8").count("```") == 4, "exercise every fence"
    install, render = map(shlex.split, preview.splitlines())
    publish, *activation = map(shlex.split, apply.splitlines())
    assert install == [
        "uv",
        "tool",
        "install",
        "--python",
        "3.14",
        "git+https://github.com/leynos/buildlimits",
    ], "install the standalone tool"
    assert render[0] == publish[0] == "build-limits-setup", (
        "use the installed entry point"
    )
    root = tmp_path / "config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root))
    _inject_host(monkeypatch, root)
    _expect_setup(*render[1:])
    output = capsys.readouterr().out
    assert not root.exists(), "review the preview before writing any file"
    _expect_setup(*publish[1:])
    path = root / "buildlimits/supervisor.toml"
    assert path.read_text(encoding="utf-8") in output, "publish the reviewed settings"
    settings = config.load(path)
    assert (settings.pool_backend, settings.slots) == ("local", 2), "two local slots"
    unit = root / "systemd/user/buildlimits-supervisor.service"
    assert unit.is_file(), "the manager can load the supervisor"
    _check_activation(unit, activation)


def _check_activation(unit: Path, commands: list[list[str]]) -> None:
    """Check the manager handover sequence against the unit setup installed."""
    reload_units, inspect, enable, ready = commands
    assert reload_units == ["systemctl", "--user", "daemon-reload"], (
        "discover new units"
    )
    assert inspect == ["systemctl", "--user", "cat", unit.name], (
        "inspect before enabling"
    )
    assert enable == ["systemctl", "--user", "enable", "--now", unit.name], (
        "start immediately"
    )
    assert ready == ["build-limits-status", "--ready"], "check readiness before Cargo"

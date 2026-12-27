"""Resolve user-site commands from the injected installed distribution record.

A temporary RECORD models a user installation whose console scripts live away
from the interpreter. Preview consumes these records and failed apply is inert.
"""

import importlib.metadata
import typing as typ
from pathlib import Path

from buildlimits import setup_cli

if typ.TYPE_CHECKING:
    import pytest


def test_user_site_scripts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """User scheme commands live outside the interpreter's bin directory."""
    home = tmp_path / "config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    base = tmp_path / ".local"
    scripts = base / "bin"
    scripts.mkdir(parents=True)
    metadata = base / "lib/python3.14/site-packages/buildlimits-1.dist-info"
    metadata.mkdir(parents=True)
    names = ["supervisor", "status", "rustc", "rustdoc", "outcome-archive"]
    records = []
    for name in names:
        script = scripts / f"build-limits-{name}"
        script.touch(mode=0o700)
        records.append(f"../../../bin/{script.name},,")
    (metadata / "RECORD").write_text("\n".join(records))
    distribution = importlib.metadata.PathDistribution(metadata)

    assert (
        setup_cli.main(
            ["--render"],
            inputs=setup_cli.system_inputs(records=lambda _: distribution.files),
        )
        == 0
    ), "render installed records"
    preview = capsys.readouterr().out
    for name in ("supervisor",):
        assert str(scripts / f"build-limits-{name}") in preview, "use recorded paths"
    (scripts / "build-limits-status").unlink()
    assert (
        setup_cli.main(
            ["--apply"],
            inputs=setup_cli.system_inputs(records=lambda _: distribution.files),
        )
        == 2
    ), "refuse incomplete metadata"
    assert not home.exists(), "invalid metadata prevents publication"

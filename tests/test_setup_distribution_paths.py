"""Resolve user-site commands from the injected installed distribution record.

A temporary RECORD models a user installation away from the interpreter.
Every required executable is validated even when it is not rendered into units.
"""

import dataclasses as dc
import importlib.metadata
import io
from pathlib import Path

import pytest

from buildlimits import setup_cli

COMMANDS = ("supervisor", "status", "rustc", "rustdoc", "outcome-archive")


@pytest.fixture
def installation(tmp_path: Path) -> tuple[Path, setup_cli.Inputs]:
    """Build recorded executable paths for an isolated user installation.

    Returns
    -------
    tuple[Path, setup_cli.Inputs]
        Script directory and injected preview command inputs.
    """
    base = tmp_path / ".local"
    scripts = base / "bin"
    scripts.mkdir(parents=True)
    metadata = base / "lib/python3.14/site-packages/buildlimits-1.dist-info"
    metadata.mkdir(parents=True)
    records = []
    for name in COMMANDS:
        script = scripts / f"build-limits-{name}"
        script.touch(mode=0o700)
        records.append(f"../../../bin/{script.name},,")
    (metadata / "RECORD").write_text("\n".join(records))
    distribution = importlib.metadata.PathDistribution(metadata)
    inputs = dc.replace(
        setup_cli.system_inputs(records=lambda _: distribution.files),
        context=dc.replace(
            setup_cli.system_inputs(records=lambda _: distribution.files).context,
            env={"XDG_CONFIG_HOME": str(tmp_path / "config")},
            home=tmp_path,
            which=lambda _: "/tools/sccache",
        ),
    )
    return scripts, inputs


@pytest.mark.parametrize("history", [False, True])
def test_user_site_rendered_commands(
    installation: tuple[Path, setup_cli.Inputs], *, history: bool
) -> None:
    """Render supervisor and selected archive paths from package records."""
    scripts, inputs = installation
    output = io.StringIO()
    arguments = ["--render", "--sccache", "--history"] if history else ["--render"]
    assert setup_cli.main(arguments, inputs=inputs, output=output) == 0, (
        "render installed records"
    )
    commands = ["supervisor", "outcome-archive"] if history else ["supervisor"]
    for name in commands:
        assert str(scripts / f"build-limits-{name}") in output.getvalue(), (
            "render the selected recorded command"
        )
    assert not (inputs.context.home / "config").exists(), (
        "preview leaves no configuration"
    )


@pytest.mark.parametrize("missing", COMMANDS)
def test_every_required_recorded_command_is_validated(
    installation: tuple[Path, setup_cli.Inputs],
    missing: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Missing validated-only commands also prevent preview and publication."""
    scripts, inputs = installation
    (scripts / f"build-limits-{missing}").unlink()
    assert setup_cli.main(["--render", "--sccache", "--history"], inputs=inputs) == 2, (
        "refuse each unusable recorded command"
    )
    assert f"build-limits-{missing}" in capsys.readouterr().err, (
        "identify the failing command"
    )
    assert not (inputs.context.home / "config").exists(), (
        "invalid metadata prevents publication"
    )

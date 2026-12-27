"""Exercise standalone composition from injected command inputs.

The command writes previews to the supplied stream. compose_plan accepts
package assets and probe readers so preview never inspects the host manager.
"""

import dataclasses as dc
import io
from pathlib import Path
from unittest import mock

from buildlimits import setup_cli, setup_host, setup_manager, setup_options


def test_preview_uses_injected_environment_and_output(tmp_path: Path) -> None:
    """An explicit root and output require no process environment patches."""
    output = io.StringIO()
    root = tmp_path / "selected"
    assert (
        setup_cli.main(
            ["--render"],
            inputs=dc.replace(
                setup_cli.system_inputs(),
                env={"XDG_CONFIG_HOME": str(root)},
                home=tmp_path,
                which=lambda _: None,
            ),
            output=output,
        )
        == 0
    ), "preview succeeds from injected command inputs"
    assert str(root / "buildlimits/supervisor.toml") in output.getvalue(), (
        "render the injected root into the selected stream"
    )
    assert not root.exists(), "preview leaves the selected root untouched"


def test_plan_uses_selected_assets_without_host_observation(tmp_path: Path) -> None:
    """Asset lookup belongs to composition and remains inert in preview."""
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "buildlimits.slice").write_text("[Slice]\n")
    probe = mock.Mock(side_effect=AssertionError("preview inspected the host"))
    inputs = setup_cli.Inputs(
        {}, tmp_path, lambda _: None, setup_cli.metadata.files, probe, assets
    )
    plan = setup_cli.compose_plan(setup_options.arguments(["--render"]), inputs)
    assert list(plan.files.values()) == ["[Slice]\n"], "render only supplied assets"
    assert plan.assets == assets and plan.probe is None, "retain preview ownership"
    probe.assert_not_called()


def test_preview_and_host_validation_do_not_activate(tmp_path: Path) -> None:
    """Read-only validation has no path to the separately supplied command."""
    activate = mock.Mock(side_effect=AssertionError("unexpected activation"))
    inputs = dc.replace(
        setup_cli.system_inputs(), home=tmp_path, env={}, activate=activate
    )
    assert setup_cli.main(["--render"], inputs=inputs, output=io.StringIO()) == 0, (
        "preview remains inert"
    )
    probe = setup_manager.HostProbe(
        lambda: True, lambda: True, lambda _: True, lambda _: True
    )
    setup_host.validate_prerequisites(setup_options.arguments([]), probe)
    units = tmp_path / "units"
    setup_host.validate_manager(units, (65536, [units]), inputs.assets)
    activate.assert_not_called()

"""Exercise standalone composition from injected command inputs.

The command writes previews to the supplied stream. compose_plan accepts
package assets and probe readers so preview never inspects the host manager.
"""

import dataclasses as dc
import io
import resource
from pathlib import Path
from unittest import mock

from buildlimits import (
    setup_cli,
    setup_host,
    setup_manager,
    setup_options,
    setup_prerequisites,
    setup_render,
)


def test_preview_uses_injected_environment_and_output(tmp_path: Path) -> None:
    """An explicit root and output require no process environment patches."""
    output = io.StringIO()
    root = tmp_path / "selected"
    assert (
        setup_cli.main(
            ["--render"],
            inputs=dc.replace(
                setup_cli.system_inputs(),
                context=dc.replace(
                    setup_cli.system_inputs().context,
                    env={"XDG_CONFIG_HOME": str(root)},
                    home=tmp_path,
                    which=lambda _: None,
                ),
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
        setup_cli.Context({}, tmp_path, lambda _: None),
        setup_cli.Package(setup_cli.metadata.files, assets=assets),
        probe,
    )
    plan = setup_cli.compose_plan(setup_options.arguments(["--render"]), inputs)
    assert list(plan.files.values()) == ["[Slice]\n"], "render only supplied assets"
    assert plan.assets == assets and not plan.apply, "retain preview ownership"
    probe.assert_not_called()


def test_preview_and_host_validation_do_not_activate(tmp_path: Path) -> None:
    """Read-only validation has no path to the separately supplied command."""
    activate = mock.Mock(side_effect=AssertionError("unexpected activation"))
    observe = mock.Mock(side_effect=AssertionError("unexpected host probe"))
    inputs = dc.replace(
        setup_cli.system_inputs(),
        context=dc.replace(setup_cli.system_inputs().context, home=tmp_path, env={}),
        probe=observe,
        activate=activate,
    )
    assert setup_cli.main(["--render"], inputs=inputs, output=io.StringIO()) == 0, (
        "preview remains inert"
    )
    probe = _available_host()
    setup_cli.validate_prerequisites(setup_options.arguments([]), probe)
    units = tmp_path / "units"
    setup_host.inspect_manager(units, (65536, [units]), inputs.package.assets)
    activate.assert_not_called()
    observe.assert_not_called()


def test_plan_without_cli_parser(tmp_path: Path) -> None:
    """Planning, rendering and validation accept the same typed choices."""
    options = setup_options.SetupOptions(slots=4)
    inputs = dc.replace(
        setup_cli.system_inputs(),
        context=dc.replace(setup_cli.system_inputs().context, home=tmp_path, env={}),
    )
    plan = setup_cli.compose_plan(options, inputs)
    fields = setup_render.asset_fields(
        options,
        None,
        setup_cli.installed_scripts(
            inputs.package.records("buildlimits"), history=False
        ),
    )
    assert plan.files == setup_render.render(
        options, tmp_path / ".config", fields, inputs.package.assets
    ), "direct rendering agrees with the composed plan"
    probe = _available_host()
    assert setup_prerequisites.host_problem(options, probe) is None, (
        "direct mode needs no cache"
    )
    setup_host.inspect_manager(
        plan.units, (resource.RLIM_INFINITY, [plan.units]), inputs.package.assets
    )


def _available_host() -> setup_manager.HostProbe:
    """Supply positive observations for direct-mode planning and validation.

    Returns
    -------
    setup_manager.HostProbe
        A host with all prerequisites available.
    """
    return setup_manager.HostProbe(
        lambda: True, lambda: True, lambda _: True, lambda _: True
    )

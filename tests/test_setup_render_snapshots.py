"""Pin selected rendered setup contracts for local and optional cache modes.

Canonical tool and configuration paths keep snapshots independent of the host.
The snapshots expose policy, command paths and restart safety directives while
unit contract tests independently verify directive semantics.
"""

import tomllib
import typing as typ
from pathlib import Path

import pytest
from test_unit_file_contract import parse_unit

from buildlimits import setup_contract, setup_options, setup_render

if typ.TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param([], id="local-direct"),
        pytest.param(["--sccache", "--history"], id="managed-sccache-history"),
        pytest.param(["--kache", "/run/kache.sock"], id="external-kache"),
    ],
)
def test_rendered_policy_and_unit_contract(
    arguments: list[str], snapshot: SnapshotAssertion
) -> None:
    """Each mode names its policy, commands and required safety directives."""
    options = setup_options.arguments(arguments)
    binary = Path("/tools/cache") if arguments else None
    scripts = {
        "supervisor": Path("/tools/supervisor"),
        "archive": Path("/tools/archive"),
    }
    files = setup_render.render(
        options,
        Path("/config"),
        setup_render.asset_fields(options, binary, scripts),
        setup_contract.ASSETS,
    )
    selected = {
        path.name: body
        for path, text in files.items()
        if (body := _selected_file(path, text))
    }
    assert selected == snapshot, (
        "review policy and service safety across selected modes"
    )


def _selected_unit_fields(text: str) -> dict[str, dict[str, list[str]]]:
    """Keep reviewer-relevant directives without empty section placeholders.

    Returns
    -------
    dict[str, dict[str, list[str]]]
        Nonempty safety and command fields by section.
    """
    keys = {
        "ExecStart",
        "ConditionPathExists",
        "Requires",
        "After",
        "KillMode",
        "Type",
        "RestartPreventExitStatus",
    }
    sections = {
        section: {key: values for key, values in fields.items() if key in keys}
        for section, fields in parse_unit(text).items()
    }
    return {section: fields for section, fields in sections.items() if fields}


def _selected_file(
    path: Path, text: str
) -> dict[str, object] | dict[str, dict[str, list[str]]] | None:
    """Keep parsed policy or a nonempty selected unit contract.

    Returns
    -------
    dict[str, object] | dict[str, dict[str, list[str]]] | None
        Parsed policy or safety fields, or no snapshot entry.
    """
    paths = {
        "/config/buildlimits/supervisor.toml": "<supervisor-config>",
        "/tools/supervisor": "<supervisor-command>",
        "/tools/archive": "<archive-command>",
        "/tools/cache": "<cache-command>",
        "/run/kache.sock": "<kache-socket>",
    }
    for original, placeholder in paths.items():
        text = text.replace(original, placeholder)
    if path.suffix == ".toml":
        return tomllib.loads(text)
    return _selected_unit_fields(text) or None

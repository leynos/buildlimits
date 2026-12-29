"""Pin selected rendered setup contracts for local and optional cache modes.

Canonical tool and configuration paths keep snapshots independent of the host.
The snapshots expose policy, command paths and restart safety directives while
unit contract tests independently verify directive semantics.
"""

import dataclasses as dc
import io
import sys
import tomllib
import typing as typ
from pathlib import Path

import pytest
from test_setup_cli import _setup_inputs
from test_unit_file_contract import parse_unit

from buildlimits import setup_cli, setup_contract, setup_options, setup_render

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
    for path, text in files.items():
        check_unit_policy(path.name, text)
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


UNIT_POLICY = (
    ("outcome-archive.timer", "Timer.OnCalendar=daily", "daily maintenance"),
    ("outcome-archive.timer", "Timer.Persistent=true", "catch up missed runs"),
    ("outcome-archive.timer", "Timer.RandomizedDelaySec=15m", "stagger starts"),
    ("outcome-archive.timer", "Timer.AccuracySec=1h", "coalesce wakeups"),
    ("outcome-archive.timer", "Install.WantedBy=timers.target", "timer activation"),
    ("outcome-archive.service", "Service.Type=oneshot", "run once per trigger"),
    ("outcome-archive.service", "Service.StateDirectoryMode=0700", "private state"),
    ("outcome-archive.service", "Service.UMask=0077", "private archive files"),
    ("outcome-archive.service", "Service.MemoryMax=512M", "bound memory"),
    ("outcome-archive.service", "Service.CPUQuota=25%", "limit CPU usage"),
    ("outcome-archive.service", "Service.TimeoutStartSec=1h", "bound runtime"),
    ("outcome-archive.service", "Service.SuccessExitStatus=75", "permit deferral"),
    ("sccache.service", "Service.Restart=always", "restore cache availability"),
    ("sccache.service", "Service.RestartSec=2", "delay restart attempts"),
    (
        "sccache.service",
        "Service.Slice=buildlimits.slice",
        "account cache resources",
    ),
    ("outcome-archive.service", "Service.NoNewPrivileges=yes", "prevent escalation"),
    ("outcome-archive.service", "Service.Nice=19", "yield CPU"),
    ("outcome-archive.service", "Service.IOSchedulingClass=idle", "yield storage"),
    ("outcome-archive.service", "Service.IOSchedulingPriority=7", "lowest priority"),
    ("outcome-archive.service", "Service.IOWeight=10", "reduce storage contention"),
    ("sccache.service", "Service.UMask=0077", "private cache files"),
    ("supervisor.service", "Service.Restart=always", "restore supervision"),
    ("supervisor.service", "Service.RestartSec=2", "delay supervisor restart"),
    ("supervisor.service", "Service.UMask=0077", "private supervisor files"),
)


def check_unit_policy(name: str, text: str) -> None:
    """Check all matching directives, e.g. restart behaviour on both daemons."""
    for unit, directive, behaviour in UNIT_POLICY:
        if name == f"buildlimits-{unit}":
            section, _, assignment = directive.partition(".")
            key, _, expected = assignment.partition("=")
            assert parse_unit(text).get(section, {}).get(key) == [expected], behaviour


def test_installed_policy(tmp_path: Path) -> None:
    """Check shipped and installed units before any manager fixture adaptations."""
    inputs = dc.replace(
        _setup_inputs(tmp_path),
        context=dc.replace(
            _setup_inputs(tmp_path).context, which=lambda _: sys.executable
        ),
    )
    assert (
        setup_cli.main(
            ["--apply", "--sccache", "--history"], inputs=inputs, output=io.StringIO()
        )
        == 0
    ), "install the complete set of managed units"
    for unit in {row[0] for row in UNIT_POLICY}:
        name = f"buildlimits-{unit}"
        for root in (setup_contract.ASSETS, tmp_path / "systemd/user"):
            check_unit_policy(name, (root / name).read_text(encoding="utf-8"))

"""Test archive-independent release qualification rules using parsed values."""

from contextlib import nullcontext

import pytest

from scripts.release_assets import ReleaseAssetError
from scripts.release_inventory import (
    _UNITS,
    qualify,
    require_entry_points,
    require_metadata,
    require_record,
    require_units,
    require_wheel_headers,
)
from scripts.release_inventory_values import (
    ReleaseInventoryValues,
    SourceValues,
    WheelValues,
)


@pytest.mark.parametrize("name", ["buildlimits", "other"])
def test_metadata_policy_accepts_only_the_expected_identity(name: str) -> None:
    """A parsed package identity must match the project version."""
    outcome = (
        pytest.raises(ReleaseAssetError, match="metadata")
        if name == "other"
        else nullcontext()
    )
    with outcome:
        require_metadata((name, "1.0.0"), "1.0.0")


def test_unit_policy_rejects_missing_or_duplicate_members() -> None:
    """Each expected provisioning file appears exactly once."""
    members = [f"buildlimits/units/{name}" for name in _UNITS]
    require_units(members)
    with pytest.raises(ReleaseAssetError, match="provisioning"):
        require_units(members[:-1])
    with pytest.raises(ReleaseAssetError, match="provisioning"):
        require_units([*members, members[0]])


def test_wheel_policy_checks_pure_python_headers() -> None:
    """Wheel tags and purelib declaration are validated from parsed headers."""
    require_wheel_headers({
        "Wheel-Version": ["1.0"],
        "Root-Is-Purelib": ["true"],
        "Tag": ["py3-none-any"],
    })
    with pytest.raises(ReleaseAssetError, match="WHEEL"):
        require_wheel_headers({"Tag": ["cp314-cp314-linux_x86_64"]})


def test_record_policy_compares_parsed_rows() -> None:
    """Manifest policy rejects a digest or row mismatch."""
    rows = [["RECORD", "", ""], ["module.py", "sha256=abc", "3"]]
    require_record(rows, list(reversed(rows)))
    with pytest.raises(ReleaseAssetError, match="RECORD"):
        require_record(rows, rows[:-1])


def test_entry_point_policy_requires_the_setup_command() -> None:
    """Installed script mapping must match the project declaration."""
    expected = {"build-limits-setup": "buildlimits.cli:main"}
    require_entry_points(expected.copy(), expected)
    with pytest.raises(ReleaseAssetError, match="console scripts"):
        require_entry_points({}, expected)


def test_qualification_uses_only_parsed_domain_values() -> None:
    """The combined policy accepts parsed values without opening files."""
    scripts = {"build-limits-setup": "buildlimits.setup_cli:main"}
    wheel = WheelValues(
        headers={
            "Wheel-Version": ["1.0"],
            "Root-Is-Purelib": ["true"],
            "Tag": ["py3-none-any"],
        },
        expected_record=[["RECORD", "", ""]],
        record=[["RECORD", "", ""]],
        members=[f"buildlimits/units/{name}" for name in _UNITS],
        metadata=("buildlimits", "1.0.0"),
        entry_points=scripts.copy(),
    )
    source = SourceValues(
        members=[f"buildlimits-1.0.0/buildlimits/units/{name}" for name in _UNITS],
        metadata=("buildlimits", "1.0.0"),
    )

    distribution = ReleaseInventoryValues(
        (
            "buildlimits-1.0.0.tar.gz",
            "buildlimits-1.0.0-py3-none-any.whl",
        ),
        wheel,
        source,
    )
    qualify("1.0.0", scripts, distribution)

    with pytest.raises(ReleaseAssetError, match="inventory"):
        qualify(
            "1.0.0",
            scripts,
            ReleaseInventoryValues(("wrong.whl",), wheel, source),
        )

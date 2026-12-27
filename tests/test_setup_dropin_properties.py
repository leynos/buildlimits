"""Protect generated systemd drop-in scopes during standalone installation.

Hyphenated unit names inherit prefix and type-wide drop-ins. The pure conflict
checks must inspect every inherited scope before publication can proceed.
"""

import string
import tempfile
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from buildlimits import setup_conflicts, setup_contract


@given(
    st.lists(
        st.text(alphabet=string.ascii_lowercase, min_size=1, max_size=8),
        min_size=2,
        max_size=5,
    ),
    st.sampled_from(["service", "slice", "timer"]),
)
def test_every_hyphenated_dropin_scope_blocks_installation(
    parts: list[str], suffix: str
) -> None:
    """Every generated prefix, exact unit and type-wide scope is checked."""
    name = "-".join(parts) + "." + suffix
    scopes = [f"{name}.d", f"{suffix}.d"] + [
        "-".join(parts[:end]) + f"-.{suffix}.d" for end in range(1, len(parts))
    ]
    with tempfile.TemporaryDirectory() as directory:
        units = Path(directory) / "units"
        assets = Path(directory) / "assets"
        units.mkdir()
        assets.mkdir()
        (assets / name).touch()
        for scope in scopes:
            dropin = units / scope
            dropin.mkdir()
            (dropin / "policy.conf").touch()
            with pytest.raises(setup_contract.SetupError, match="conflicting"):
                setup_conflicts.check_units([units], units, assets)
            (dropin / "policy.conf").unlink()
            dropin.rmdir()


@pytest.mark.parametrize(
    "name", ["slice.d", "service.d", "timer.d", "buildlimits-supervisor.service.d"]
)
def test_only_empty_general_dropin_directories_are_allowed(
    tmp_path: Path, name: str
) -> None:
    """Empty type-wide directories are harmless, unit-specific ownership is not."""
    units = tmp_path / "units"
    assets = tmp_path / "assets"
    units.mkdir()
    assets.mkdir()
    (assets / "buildlimits-supervisor.service").touch()
    (assets / "buildlimits.slice").touch()
    (assets / "buildlimits-outcome-archive.timer").touch()
    (units / name).mkdir()
    if name == "buildlimits-supervisor.service.d":
        with pytest.raises(setup_contract.SetupError, match="conflicting"):
            setup_conflicts.check_units([units], units, assets)
    else:
        setup_conflicts.check_units([units], units, assets)

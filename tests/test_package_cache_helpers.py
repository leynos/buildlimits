"""The package-cache scenario's own measurements, checked without Cargo.

A harness defect was found in review of issue #115: the measured Cargo commands
inherited settings the preparation step drops. These tests pin the fix with
plain dictionaries, so a host without Cargo or a systemd user manager still
judges it.
"""

import pytest
from package_cache_scenario import INHERITED_CARGO_SETTINGS, strip_inherited_settings

RIG_OWNED = ("CARGO_HOME", "CARGO_TARGET_DIR")
HOST_ONLY_SETTINGS = [n for n in INHERITED_CARGO_SETTINGS if n not in RIG_OWNED]


@pytest.mark.parametrize("name", HOST_ONLY_SETTINGS)
def test_inherited_cargo_settings_are_removed(name: str) -> None:
    """Every host-only setting the preparation step drops is dropped here too."""
    environment = {name: "inherited", "PATH": "/usr/bin"}

    assert name not in strip_inherited_settings(environment), (
        f"{name} would leak into the measured Cargo commands"
    )


def test_the_variables_the_rig_owns_survive_the_strip() -> None:
    """The rig sets its own Cargo home and target directory; they are kept."""
    environment = {
        "CARGO_HOME": "/rig/cargo-home",
        "CARGO_TARGET_DIR": "/rig/target",
        "CARGO_NET_OFFLINE": "true",
        "PATH": "/usr/bin",
    }

    assert strip_inherited_settings(environment) == {
        "CARGO_HOME": "/rig/cargo-home",
        "CARGO_TARGET_DIR": "/rig/target",
        "PATH": "/usr/bin",
    }, "only the host's own settings are dropped"

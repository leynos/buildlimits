"""The package-cache scenario's own measurements, checked without Cargo.

Two harness defects were found in review of issue #115. The measured Cargo
commands inherited settings the preparation step drops, and a waiter's
duration took its end from a clock read after the holder had finished. These
tests pin both fixes with plain processes and plain dictionaries, so a host
without Cargo or a systemd user manager still judges them.
"""

import subprocess
import sys
import time

import pytest
from package_cache_knock_on import ExitClock
from package_cache_scenario import INHERITED_CARGO_SETTINGS, strip_inherited_settings

RIG_OWNED = ("CARGO_HOME", "CARGO_TARGET_DIR")
HOST_ONLY_SETTINGS = [n for n in INHERITED_CARGO_SETTINGS if n not in RIG_OWNED]
EXIT_AFTER_SECONDS = 0.3
OBSERVER_DELAY_SECONDS = 1.0


def test_the_exit_clock_ignores_a_late_observer() -> None:
    """The recorded exit time is the process's, not the moment someone looked."""
    command = [sys.executable, "-c", f"import time; time.sleep({EXIT_AFTER_SECONDS})"]
    with subprocess.Popen(command) as process:
        started = time.monotonic()
        clock = ExitClock(process)

        # A slow observer: nothing reads the process for far longer than it ran.
        time.sleep(EXIT_AFTER_SECONDS + OBSERVER_DELAY_SECONDS)
        ended = clock.ended_at(timeout=5)

    assert ended - started < EXIT_AFTER_SECONDS + OBSERVER_DELAY_SECONDS / 2, (
        "the clock took the observer's delay as part of the process's life"
    )
    assert ended - started >= EXIT_AFTER_SECONDS * 0.5, "the clock read too early"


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

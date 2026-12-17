"""The package-cache scenario's own measurements, checked without Cargo.

Two harness defects were found in review of issue #115. The measured Cargo
commands inherited settings the preparation step drops, and a waiter's
duration took its end from a clock read after the holder had finished. These
tests pin both fixes with plain processes and plain dictionaries, so a host
without Cargo or a systemd user manager still judges them.
"""

import threading

import pytest
from package_cache_knock_on import ExitClock
from package_cache_scenario import INHERITED_CARGO_SETTINGS, strip_inherited_settings

RIG_OWNED = ("CARGO_HOME", "CARGO_TARGET_DIR")
HOST_ONLY_SETTINGS = [n for n in INHERITED_CARGO_SETTINGS if n not in RIG_OWNED]
EXIT_WAIT_SECONDS = 30
"""Ceiling on waiting for a stamped exit; it only bounds a hung test."""


class _Process:
    """A process that exits when the test sets ``exited``, as a ``Popen`` would."""

    def __init__(self) -> None:
        """Start running."""
        self.exited = threading.Event()

    def wait(self) -> int:
        """Block until the test sets ``exited``.

        Returns
        -------
        int
            A zero status.
        """
        self.exited.wait()
        return 0


def test_the_exit_clock_ignores_a_late_observer() -> None:
    """The recorded exit time is the process's, not the moment someone looked."""
    process, now = _Process(), [10.0]
    exit_clock = ExitClock(process, lambda: now[0]).start()

    now[0] = 12.0
    process.exited.set()
    first = exit_clock.ended_at(timeout=EXIT_WAIT_SECONDS)
    # A slow observer: the clock moves on long before anyone reads it again.
    now[0] = 500.0
    second = exit_clock.ended_at(timeout=EXIT_WAIT_SECONDS)

    assert first == pytest.approx(12.0), "the exit was stamped when the process ended"
    assert second == first, "a later read returns the same recorded time"


def test_the_exit_clock_refuses_to_report_a_process_that_is_still_running() -> None:
    """Asking before the exit is an error, not a guess at the time."""
    process = _Process()
    exit_clock = ExitClock(process, lambda: 1.0).start()

    with pytest.raises(RuntimeError, match="had not exited"):
        exit_clock.ended_at(timeout=0)

    process.exited.set()
    assert exit_clock.ended_at(timeout=EXIT_WAIT_SECONDS) == pytest.approx(1.0), (
        "and then it can"
    )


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

"""Opt-in proof of handle reclamation on a dedicated one-slot Guildmaster."""

import contextlib
import os
from pathlib import Path

import pytest
from harness_config import write_config
from systemd_harness import Harness, systemd_user_marks, wait_for

pytestmark = systemd_user_marks("needs two independent supervisor units")


def test_shared_reclamation() -> None:
    """A second independent supervisor waits until the first loses its handle."""
    path = os.environ.get("BUILD_LIMITS_DEDICATED_GUILD")
    if not path:
        pytest.skip("requires a dedicated one-slot test device")
    device = Path(path)
    assert device.is_char_device(), "qualification needs a real device"
    live = Path("/dev/guild")
    if live.exists():
        assert device.stat().st_rdev != live.stat().st_rdev, (
            "production budget must remain untouched"
        )
    with contextlib.ExitStack() as stack:
        first = stack.enter_context(contextlib.closing(Harness(1)))
        second = stack.enter_context(contextlib.closing(Harness(1)))
        for harness in (first, second):
            harness.pool = device
            write_config(harness)
            harness.start()
        with first.compile("sleep 20") as owner:
            assert wait_for(lambda: first.status()["held"] == 1), (
                "first supervisor holds the only slot"
            )
            with second.compile("true") as waiter:
                assert wait_for(lambda: bool(second.status()["queued"])), (
                    "second supervisor waits"
                )
                assert waiter.poll() is None, "no compile bypasses the held grant"
                first.kill_supervisor()
                assert waiter.wait(timeout=10) == 0, "the closed handle restores a slot"
            owner.wait(timeout=30)

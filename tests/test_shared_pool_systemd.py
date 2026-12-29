"""Verify shared reclamation with two supervisors and a real Guildmaster.

These opted-in scenarios use a dedicated device to exercise independent owner
lifetime and restart exclusion. LocalPool unit tests cover private capacity.
"""

import contextlib
import os
from pathlib import Path

import pytest
from harness_config import write_config
from harness_processes import own_process
from systemd_harness import Harness, systemd_user_marks, wait_for

pytestmark = systemd_user_marks("needs two independent supervisor units")


@pytest.mark.parametrize("legacy_owner", [False, True], ids=["explicit", "upgrade"])
def test_shared_reclamation(*, legacy_owner: bool) -> None:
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
            # A rolling upgrade must preserve one machine-wide budget even
            # while the older configuration lacks a backend selector.
            write_config(harness, is_legacy=legacy_owner and harness is first)
            harness.start()
        owner = own_process(stack, first.compile("sleep 20"))
        assert wait_for(lambda: first.status()["held"] == 1), (
            "first supervisor holds the only slot"
        )
        waiter = own_process(stack, second.compile("true"))
        assert wait_for(lambda: bool(second.status()["queued"])), (
            "second supervisor waits"
        )
        assert waiter.poll() is None, "no compile bypasses the held grant"
        first.kill_supervisor()
        assert waiter.wait(timeout=10) == 0, "the closed handle restores a slot"
        owner.wait(timeout=30)

"""Real-systemd acceptance: a stop held open by a build is loud, then completes.

An operator restarts a supervisor while a compile runs long. The unit keeps
``TimeoutStopSec=infinity`` (ADR 001), so nothing may kill the build or the
supervisor; instead the stop is reported as slow after one drain timeout and as
blocked after five (ADR 018). A two second drain timeout keeps the scenario
short: slow arrives at two seconds and blocked at ten. Releasing the build must
then let the stop finish cleanly, with the build's own exit status.
"""

import os
import select
import subprocess

import pytest
from harness_processes import journal_records
from restart_world import (
    RestartWorld,
    assert_whole_again,
    finish,
    full_journal,
    started_marker,
    stopping,
)
from systemd_harness import Harness, systemd_user_marks, wait_for

pytestmark = [
    *systemd_user_marks("needs a systemd user manager and busctl"),
    pytest.mark.timeout(180),
]

DRAIN_SECONDS = 2.0
WARNING = "4"
ERROR = "3"


def _stop_lines(harness: Harness, label: str) -> list[dict[str, str]]:
    """Select the supervisor's ``stop <label>`` journal records.

    Returns
    -------
    list[dict[str, str]]
        The records, oldest first, with their journal priority.
    """
    prefix = f"build-limits-supervisor: stop {label}:"
    return [
        record
        for record in journal_records(harness.unit, lines=600)
        if str(record.get("MESSAGE", "")).startswith(prefix)
    ]


def _stage(harness: Harness) -> str:
    """Read the status document's stop stage."""
    return str(harness.status()["stop_stage"])


def _capture_ready_stderr(
    process: subprocess.Popen[bytes], captured: bytearray
) -> None:
    """Drain stderr bytes already written by a live adapter."""
    stream = process.stderr
    assert stream is not None, "the waiter must expose its captured stderr"
    descriptor = stream.fileno()
    while select.select([descriptor], [], [], 0)[0]:
        chunk = os.read(descriptor, 65536)
        if not chunk:
            return
        captured.extend(chunk)


def test_a_stop_held_open_is_reported_slow_then_blocked_then_completes(
    world: RestartWorld,
) -> None:
    """The stage and journal priority escalate while the build is untouched."""
    harness = world.supervisor_draining_in(1, DRAIN_SECONDS)
    marker = started_marker(harness, "running")
    release = started_marker(harness, "release")
    assert _stage(harness) == "none", "no stop, no stage"
    build = world.build(
        harness,
        f"echo $$ > {marker}; while [ ! -e {release} ]; do sleep 0.2; done; exit 5",
    )
    assert wait_for(marker.exists), harness.journal()

    waiter = world.build(harness, "exit 7", env={"BUILD_LIMITS_HEARTBEAT_SECS": "0.1"})
    assert wait_for(lambda: bool(harness.status()["queued"])), harness.journal()
    command = world.restart(harness)
    assert wait_for(lambda: stopping(harness), timeout=15), harness.journal()
    stages: list[str] = []
    assert wait_for(
        lambda: stages.append(_stage(harness)) or stages[-1] == "blocked", timeout=60
    ), (stages, full_journal(harness))
    assert "slow" in stages, f"the stop was slow before it was blocked: {stages}"
    assert build.poll() is None, "a blocked stop does not cancel the build"
    assert command.poll() is None, "and systemd does not end the stop"

    # The status turns blocked on the clock and the line follows on the next
    # tick, so wait for the line rather than assume it is already written.
    assert wait_for(lambda: bool(_stop_lines(harness, "blocked")), timeout=30), (
        full_journal(harness)
    )
    slow, blocked = _stop_lines(harness, "slow"), _stop_lines(harness, "blocked")
    assert slow, full_journal(harness)
    assert {record["PRIORITY"] for record in slow} == {WARNING}, "slow is a warning"
    assert {record["PRIORITY"] for record in blocked} == {ERROR}, "blocked is an error"
    assert all("req" not in str(r["MESSAGE"]) for r in (*slow, *blocked)), (
        "the lines carry counts, not request identifiers"
    )

    rendered = subprocess.run(
        [str(harness.status_command)],
        env=harness.env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert "stop blocked:" in rendered.stdout, (
        "the journal must expose the blocked stage"
    )
    assert waiter.poll() is None, (
        "the queued adapter still waits through a blocked stop"
    )
    waiter_stderr = bytearray()
    assert wait_for(
        lambda: (
            _capture_ready_stderr(waiter, waiter_stderr)
            or b"supervisor stop (blocked)" in waiter_stderr
        ),
        timeout=30,
    ), (
        bytes(waiter_stderr).decode(errors="replace"),
        full_journal(harness),
    )
    release.write_text("go")
    status, err = finish(build)
    assert status == 5, f"the build ended with its own exit status: {err}"
    queued_status, queued_err = finish(waiter)
    queued_err = bytes(waiter_stderr).decode(errors="replace") + queued_err
    assert queued_status == 7, queued_err
    assert "supervisor stop (blocked)" in queued_err, queued_err
    assert command.wait(timeout=90) == 0, command.stderr
    assert_whole_again(harness)
    assert _stage(harness) == "none", "the new supervisor is not stopping"

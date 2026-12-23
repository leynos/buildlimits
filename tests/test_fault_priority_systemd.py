"""Real-journal evidence that faults carry their priority and are found.

Issue #110: a healthy host writes nothing at warning, and a fault shows up in
``journalctl -p warning``. These scenarios run against an isolated supervisor
under the real user manager, read journald's own ``PRIORITY`` field, and run
``build-limits-status`` as a process with no injected manager reader.
"""

import contextlib
import subprocess
import typing as typ
import uuid

import pytest
from cache_recovery_systemd_world import RecoveryWorld
from harness_processes import journal_records
from harness_units import manager_env, stop_units, unit_properties
from systemd_harness import Harness, kill_group, systemd_user_marks, wait_for

from buildlimits import unit_faults

if typ.TYPE_CHECKING:
    import collections.abc as cabc

pytestmark = [
    *systemd_user_marks("needs a systemd user manager and busctl"),
    pytest.mark.timeout(180),
]

ADMITTING = "build-limits-supervisor: admitting up to"
UNREACHABLE = "the managed sccache server is unreachable; compiling directly"
INFO = "6"
WARNING = "4"
RETAINED = "retained detached work"
RECOVERY_OPENED = "manual recovery of the managed cache"
# What the warning filter may show once the recovery opens: its own line and
# metric, and the unreachable cache that stopping the managed server causes.
OPENING_WARNINGS = (
    RECOVERY_OPENED,
    "metric cache_recovery",
    "metric cache_reachability",
    UNREACHABLE,
)


@contextlib.contextmanager
def _supervisor() -> cabc.Generator[Harness]:
    """Run one isolated cached supervisor, closed afterwards.

    Yields
    ------
    Harness
        The started harness.
    """
    harness = Harness(1, cached=True)
    try:
        harness.start()
        yield harness
    finally:
        harness.close()


def _lines(harness: Harness, needle: str) -> list[dict[str, typ.Any]]:
    """Select the supervisor's journal records whose message contains ``needle``.

    Returns
    -------
    list[dict[str, Any]]
        The decoded records, oldest first.
    """
    return [
        record
        for record in journal_records(harness.unit, lines=600)
        if needle in str(record.get("MESSAGE", ""))
    ]


def test_a_fault_line_carries_warning_and_a_routine_line_does_not() -> None:
    """Losing the cache warns in journald; ordinary start-up stays at info."""
    with _supervisor() as harness:
        admitting = _lines(harness, ADMITTING)
        assert admitting, "the supervisor announced its capacity"
        assert {r["PRIORITY"] for r in admitting} == {INFO}, "a healthy line is info"

        stop_units([harness.sccache_unit])
        assert wait_for(lambda: bool(_lines(harness, UNREACHABLE)), timeout=90), (
            harness.journal()
        )
        faults = _lines(harness, UNREACHABLE)
        assert {r["PRIORITY"] for r in faults} == {WARNING}, (
            "systemd parsed the prefix as the priority, not as message text"
        )


def test_an_opened_recovery_is_found_by_the_warning_filter() -> None:
    """An opened recovery is in ``-p warning``; start-up and retention are not."""
    world = RecoveryWorld()
    try:
        harness = world.harness
        harness.start()
        unit = harness.unit
        assert not journal_records(unit, lines=600, priority="warning"), (
            "a healthy start-up writes nothing at warning or above"
        )

        world.start_waiting_build("sleep 300")
        world.release_jobserver()
        assert wait_for(lambda: harness.server_children() >= 1, timeout=30), (
            harness.journal()
        )
        build = world.processes[0]
        world.cancelled.append(build)
        kill_group(build)
        build.wait(timeout=30)
        assert wait_for(lambda: RETAINED in harness.drain_fault(), timeout=30), (
            harness.journal()
        )
        retention = _lines(harness, RETAINED)
        assert retention, "the retention was journalled"
        assert {r["PRIORITY"] for r in retention} == {INFO}, "retention is routine"
        assert not journal_records(unit, lines=600, priority="warning"), (
            "a retained token alone is not a warning"
        )

        assert world.recover().returncode == 0, world.recovered
        opened = _lines(harness, RECOVERY_OPENED)
        assert opened, harness.journal()
        assert {r["PRIORITY"] for r in opened} == {WARNING}, "the opening warns"
        warned = journal_records(unit, lines=600, priority="warning")
        assert {r["PRIORITY"] for r in warned} <= {"0", "1", "2", "3", WARNING}, (
            "the filter shows nothing below warning"
        )
        unrelated = [
            str(r.get("MESSAGE", ""))
            for r in warned
            if not any(known in str(r.get("MESSAGE", "")) for known in OPENING_WARNINGS)
        ]
        assert any(RECOVERY_OPENED in str(r.get("MESSAGE", "")) for r in warned), (
            "journalctl -p warning finds the injected fault"
        )
        assert not unrelated, (
            f"the filter shows only the injected recovery: {unrelated}"
        )
    finally:
        world.close()


@pytest.fixture
def failed_unit() -> cabc.Iterator[str]:
    """Start a ``buildlimits-*`` oneshot that fails, and clear it afterwards.

    Yields
    ------
    str
        The failed unit's name.
    """
    unit = f"buildlimits-itest-{uuid.uuid4().hex[:8]}.service"
    # The manager may create the unit and the call still time out, so clearing
    # it must cover the call too. Stopping a unit that never started is harmless.
    try:
        subprocess.run(
            [
                "/usr/bin/systemd-run",
                "--user",
                "--quiet",
                f"--unit={unit}",
                "/bin/false",
            ],
            env=manager_env(),
            check=True,
            timeout=30,
        )
        assert wait_for(
            lambda: unit_properties(unit, "ActiveState")["ActiveState"] == "failed",
            timeout=30,
        ), "the oneshot failed"
        yield unit
    finally:
        stop_units([unit])


def test_a_failed_unit_is_read_from_the_real_manager(failed_unit: str) -> None:
    """The default reader asks the real user manager and finds the unit."""
    reading = unit_faults.read_units()
    assert reading.error is None, reading.error
    assert failed_unit in {fault.name for fault in reading.failed}, reading.failed


def test_the_status_command_names_a_failed_unit_and_keeps_its_exit_status(
    failed_unit: str,
) -> None:
    """The command run as a process, with no injected reader, names the unit."""
    with _supervisor() as harness:
        result = subprocess.run(
            [str(harness.status_command)],
            env=harness.env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert f"failed unit {failed_unit}: " in result.stdout, result.stdout
        assert result.returncode == 0, "a failed neighbour never changes the exit"

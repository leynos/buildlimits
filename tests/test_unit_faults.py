"""``build-limits-status`` reports failed buildlimits units and queued jobs."""

import json
import subprocess
import sys
import typing as typ
from pathlib import Path
from unittest import mock

import pytest
from unit_manager_double import ARCHIVE, SUPERVISOR, job_row, manager, reply, unit_row

from buildlimits import status_cli, unit_faults
from buildlimits.status_render import render

if typ.TYPE_CHECKING:
    import collections.abc as cabc

HEALTHY = {"healthy": True, "capacity": 2, "held": 0, "cache_mode": "direct"}


def test_a_failed_unit_is_read_from_the_user_manager() -> None:
    """The archive's failed oneshot is found without any journal parsing."""
    reading = unit_faults.read_units(manager([unit_row(ARCHIVE)], []))
    assert reading.error is None, "the manager answered"
    assert [fault.name for fault in reading.failed] == [ARCHIVE], "the failed unit"
    assert reading.failed[0].sub_state == "failed", "its sub-state"


def test_only_buildlimits_jobs_are_reported() -> None:
    """A queued stop of the supervisor matters; another unit's job does not."""
    jobs = [
        job_row(SUPERVISOR, "stop", "running"),
        job_row("other.service", "start", "waiting"),
    ]
    reading = unit_faults.read_units(manager([], jobs))
    assert [(job.unit, job.job_type, job.state) for job in reading.jobs] == [
        (SUPERVISOR, "stop", "running")
    ], "the supervisor's stop job alone"


def test_a_last_failed_unit_is_never_dropped_behind_many_others() -> None:
    """65 matching rows are all reported, so a late archive failure shows."""
    failed = [unit_row(f"buildlimits-watchdog-{n}.service") for n in range(64)]
    jobs = [
        job_row(f"buildlimits-job-{n}.service", "stop", "waiting") for n in range(64)
    ]
    reading = unit_faults.read_units(
        manager(
            [*failed, unit_row(ARCHIVE)],
            [*jobs, job_row(SUPERVISOR, "stop", "running")],
        )
    )
    assert len(reading.failed) == 65, "no failed unit is omitted"
    assert reading.failed[-1].name == ARCHIVE, "the 65th row is the archive failure"
    assert len(reading.jobs) == 65, "no pending job is omitted"
    assert reading.jobs[-1].unit == SUPERVISOR, "the 65th job is the supervisor's"


def test_the_query_names_the_failed_state_and_the_unit_pattern() -> None:
    """The manager filters, so a host with many units answers only ours."""
    calls: list[list[str]] = []

    def run(argv: cabc.Sequence[str]) -> subprocess.CompletedProcess[str]:
        """Record the call and answer with no rows."""
        calls.append(list(argv))
        return reply(
            "a(ssssssouso)" if "ListUnitsByPatterns" in argv else "a(usssoo)", []
        )

    unit_faults.read_units(run)
    listing = next(argv for argv in calls if "ListUnitsByPatterns" in argv)
    tail = listing[listing.index("ListUnitsByPatterns") + 1 :]
    assert tail == ["asas", "1", "failed", "1", unit_faults.UNIT_PATTERN], tail


@pytest.mark.parametrize(
    "runner",
    [
        lambda argv: subprocess.CompletedProcess(argv, 1, "", "no bus"),
        lambda argv: subprocess.CompletedProcess(argv, 0, "not json", ""),
        lambda argv: subprocess.CompletedProcess(
            argv, 0, json.dumps({"type": "s", "data": ["x"]}), ""
        ),
    ],
    ids=["bus-refused", "not-json", "wrong-signature"],
)
def test_an_unreadable_manager_is_reported_not_raised(runner: object) -> None:
    """Status still prints when the user bus cannot be reached."""
    reading = unit_faults.read_units(typ.cast("typ.Any", runner))
    assert reading.error, "the failure is carried as text"
    assert not reading.failed, "nothing is claimed about the units"


def test_a_failed_unit_is_rendered_and_a_clean_host_is_quiet() -> None:
    """The text report names the unit; a healthy host adds no line."""
    failed = unit_faults.read_units(manager([unit_row(ARCHIVE)], []))
    text = render({**HEALTHY, "units": unit_faults.as_document(failed)})
    assert f"failed unit {ARCHIVE}" in text, text
    clean = render({
        **HEALTHY,
        "units": unit_faults.as_document(unit_faults.read_units(manager([], []))),
    })
    assert "unit" not in clean, clean


def test_the_command_reports_a_failed_unit_in_text_and_json(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One command shows the supervisor's state and the failed archive unit."""

    def units() -> unit_faults.UnitReading:
        """Read one failed archive unit."""
        return unit_faults.read_units(manager([unit_row(ARCHIVE)], []))

    assert status_cli.main([], query=lambda: dict(HEALTHY), units=units) == 0, (
        "a failed side unit does not change the supervisor's health exit status"
    )
    assert f"failed unit {ARCHIVE}" in capsys.readouterr().out, "text report"
    status_cli.main(["--json"], query=lambda: dict(HEALTHY), units=units)
    document = json.loads(capsys.readouterr().out)
    assert document["units"]["failed"][0]["unit"] == ARCHIVE, "JSON report"


def test_an_unreachable_supervisor_still_reports_failed_units(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A dead supervisor is when its failed neighbours matter most."""

    def refuse() -> dict[str, object]:
        """Fail as an unreachable supervisor does."""
        raise status_cli.status_client.StatusQueryError("down")

    def units() -> unit_faults.UnitReading:
        """Read one failed supervisor unit."""
        return unit_faults.read_units(manager([unit_row(SUPERVISOR)], []))

    assert status_cli.main([], query=refuse, units=units) == 1, "still a failure"
    assert f"failed unit {SUPERVISOR}" in capsys.readouterr().err, "named on stderr"


def test_the_entry_point_supplies_the_real_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The installed command wires the real manager reader and forwards exit status."""
    command = mock.Mock(return_value=3)
    monkeypatch.setattr(status_cli, "main", command)
    assert status_cli.entry_point() == 3, "the command's exit status survives"
    command.assert_called_once_with(units=unit_faults.read_units)


def test_an_injected_query_reads_units_only_when_a_reader_is_injected(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A test double for the supervisor never reaches the machine's own manager."""
    status_cli.main(["--json"], query=lambda: dict(HEALTHY), units=None)
    assert "units" not in json.loads(capsys.readouterr().out), "document unchanged"


def test_installed_status_reports_both_unreachable_services(tmp_path: Path) -> None:
    """The installed command consults the unit reader even when status fails."""
    command = Path(sys.executable).with_name("build-limits-status")
    # Keep both the supervisor socket and busctl lookup away from the host.
    result = subprocess.run(
        [str(command)],
        cwd=tmp_path,
        env={"BUILD_LIMITS_SOCKET": "missing.sock", "PATH": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 1, "an unavailable supervisor fails the command"
    assert "cannot query the supervisor at missing.sock" in result.stderr, (
        "the console script queried the selected supervisor"
    )
    assert "units unreadable:" in result.stderr, (
        "the console script also consulted the user manager reader"
    )

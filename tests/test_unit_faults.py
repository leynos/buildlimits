"""``build-limits-status`` reports failed buildlimits units and queued jobs."""

import json
import subprocess
import typing as typ

import pytest

from buildlimits import status_cli, unit_faults
from buildlimits.status_render import render

if typ.TYPE_CHECKING:
    import collections.abc as cabc

ARCHIVE = "buildlimits-outcome-archive.service"
SUPERVISOR = "buildlimits-supervisor.service"
HEALTHY = {"healthy": True, "capacity": 2, "held": 0, "cache_mode": "direct"}


def _unit_row(name: str, active: str = "failed", sub: str = "failed") -> list[object]:
    """Describe one unit as ListUnitsByPatterns answers."""
    return [name, name, "loaded", active, sub, "", "/org/unit", 0, "", "/"]


def _job_row(unit: str, kind: str, state: str) -> list[object]:
    """Describe one job as ListJobs answers."""
    return [7, unit, kind, state, "/org/job", "/org/unit"]


def _reply(
    signature: str, rows: list[list[object]]
) -> subprocess.CompletedProcess[str]:
    """Wrap rows in the typed JSON envelope ``busctl --json=short`` prints."""
    body = json.dumps({"type": signature, "data": [rows]})
    return subprocess.CompletedProcess([], 0, body, "")


def manager(
    failed: list[list[object]], jobs: list[list[object]]
) -> cabc.Callable[[cabc.Sequence[str]], subprocess.CompletedProcess[str]]:
    """Answer the two manager calls the reader makes, recording nothing else."""

    def run(argv: cabc.Sequence[str]) -> subprocess.CompletedProcess[str]:
        """Answer one of the two calls from the scripted rows."""
        if "ListUnitsByPatterns" in argv:
            return _reply("a(ssssssouso)", failed)
        assert "ListJobs" in argv, f"unexpected manager call: {argv}"
        return _reply("a(usssoo)", jobs)

    return run


def test_a_failed_unit_is_read_from_the_user_manager() -> None:
    """The archive's failed oneshot is found without any journal parsing."""
    reading = unit_faults.read_units(manager([_unit_row(ARCHIVE)], []))
    assert reading.error is None, "the manager answered"
    assert [fault.name for fault in reading.failed] == [ARCHIVE], "the failed unit"
    assert reading.failed[0].sub_state == "failed", "its sub-state"


def test_only_buildlimits_jobs_are_reported() -> None:
    """A queued stop of the supervisor matters; another unit's job does not."""
    jobs = [
        _job_row(SUPERVISOR, "stop", "running"),
        _job_row("other.service", "start", "waiting"),
    ]
    reading = unit_faults.read_units(manager([], jobs))
    assert [(job.unit, job.job_type, job.state) for job in reading.jobs] == [
        (SUPERVISOR, "stop", "running")
    ], "the supervisor's stop job alone"


def test_a_last_failed_unit_is_never_dropped_behind_many_others() -> None:
    """65 matching rows are all reported, so a late archive failure shows."""
    failed = [_unit_row(f"buildlimits-watchdog-{n}.service") for n in range(64)]
    jobs = [
        _job_row(f"buildlimits-job-{n}.service", "stop", "waiting") for n in range(64)
    ]
    reading = unit_faults.read_units(
        manager(
            [*failed, _unit_row(ARCHIVE)],
            [*jobs, _job_row(SUPERVISOR, "stop", "running")],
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
        return _reply(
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
    failed = unit_faults.read_units(manager([_unit_row(ARCHIVE)], []))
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
        return unit_faults.read_units(manager([_unit_row(ARCHIVE)], []))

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
        return unit_faults.read_units(manager([_unit_row(SUPERVISOR)], []))

    assert status_cli.main([], query=refuse, units=units) == 1, "still a failure"
    assert f"failed unit {SUPERVISOR}" in capsys.readouterr().err, "named on stderr"


def test_an_injected_query_reads_no_host_state(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A test double for the supervisor never reaches the machine's own manager."""
    status_cli.main(["--json"], query=lambda: dict(HEALTHY))
    assert "units" not in json.loads(capsys.readouterr().out), "document unchanged"

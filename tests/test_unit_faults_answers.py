"""The unit reader keeps what it learnt and says what it could not trust.

Each manager call is read on its own, so one refused call does not discard the
other's findings. A row that does not fit the method's signature is an error,
not an absent unit, and an error never exceeds the bound the status line has
room for.
"""

import json
import subprocess
import typing as typ

import hypothesis as hp
import hypothesis.strategies as st
import pytest
from unit_manager_double import ARCHIVE, SUPERVISOR, job_row, manager, reply, unit_row

from buildlimits import status_cli, systemd, unit_faults
from buildlimits.status_render import render

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    type Run = cabc.Callable[[cabc.Sequence[str]], subprocess.CompletedProcess[str]]

HEALTHY = {"healthy": True, "capacity": 2, "held": 0, "cache_mode": "direct"}
BOUND = 240
UNIT_SIGNATURE = "a(ssssssouso)"
JOB_SIGNATURE = "a(usssoo)"


def refusing(method: str, stderr: str, answer: Run) -> Run:
    """Refuse ``method`` with ``stderr`` and delegate every other call."""

    def run(argv: cabc.Sequence[str]) -> subprocess.CompletedProcess[str]:
        """Refuse the named call as a busy bus does."""
        if method in argv:
            return subprocess.CompletedProcess(argv, 1, "", stderr)
        return answer(argv)

    return run


def test_a_failed_unit_survives_a_refused_job_listing() -> None:
    """Only ListJobs fails: the archive failure is still reported."""
    run = refusing("ListJobs", "busy", manager([unit_row(ARCHIVE)], []))

    reading = unit_faults.read_units(run)

    assert [fault.name for fault in reading.failed] == [ARCHIVE], "the failure kept"
    assert reading.error == "public user bus: busy", "the refusal is still named"


def test_a_pending_job_survives_a_refused_unit_listing() -> None:
    """Only ListUnitsByPatterns fails: the pending job is still reported."""
    jobs = [job_row(SUPERVISOR, "stop", "running")]
    run = refusing("ListUnitsByPatterns", "busy", manager([], jobs))

    reading = unit_faults.read_units(run)

    assert [job.unit for job in reading.jobs] == [SUPERVISOR], "the job kept"
    assert reading.error == "public user bus: busy", "the refusal is still named"


def test_both_refusals_are_named_once_each() -> None:
    """Two different refusals are both reported; the same one is not doubled."""
    both = refusing(
        "ListJobs", "jobs busy", refusing("ListUnitsByPatterns", "x", manager([], []))
    )

    reading = unit_faults.read_units(both)

    assert reading.error == "public user bus: x; public user bus: jobs busy", (
        "each refused call is named"
    )
    twice = unit_faults.read_units(
        lambda argv: subprocess.CompletedProcess(argv, 1, "", "no bus")
    )
    assert twice.error == "public user bus: no bus", (
        "an identical refusal is named once"
    )


def test_a_partial_reading_is_rendered_with_its_error() -> None:
    """The text report names the failed unit and that the manager was unreadable."""
    run = refusing("ListJobs", "busy", manager([unit_row(ARCHIVE)], []))

    text = render({
        **HEALTHY,
        "units": unit_faults.as_document(unit_faults.read_units(run)),
    })

    assert f"failed unit {ARCHIVE}: failed" in text.splitlines(), text
    assert "units unreadable: public user bus: busy" in text.splitlines(), text


MALFORMED_UNITS = {
    "short row": [ARCHIVE],
    "not a list": "buildlimits-outcome-archive.service",
    "name not a string": [7, "d", "loaded", "failed", "failed", "", "/o", 0, "", "/"],
    "state not a string": [ARCHIVE, "d", "loaded", 1, "failed", "", "/o", 0, "", "/"],
    "extra field": [*unit_row(ARCHIVE), "extra"],
}


@pytest.mark.parametrize("row", MALFORMED_UNITS.values(), ids=MALFORMED_UNITS)
def test_a_malformed_unit_row_is_an_error_not_a_clean_reading(row: object) -> None:
    """A signed envelope with a bad row must not read as no failed units."""
    run = manager([typ.cast("list[object]", row)], [])

    reading = unit_faults.read_units(run)

    assert reading.error, "the malformed row is reported"
    assert "malformed row" in reading.error, reading.error
    assert not reading.failed, "nothing is claimed about the units"


MALFORMED_JOBS = {
    "short row": [7, SUPERVISOR],
    "not a list": "stop",
    "id not an integer": ["7", SUPERVISOR, "stop", "running", "/j", "/u"],
    "unit not a string": [7, None, "stop", "running", "/j", "/u"],
}


@pytest.mark.parametrize("row", MALFORMED_JOBS.values(), ids=MALFORMED_JOBS)
def test_a_malformed_job_row_is_an_error_not_a_clean_reading(row: object) -> None:
    """A short or mistyped job row is reported, with the unit rows kept."""
    run = manager([unit_row(ARCHIVE)], [typ.cast("list[object]", row)])

    reading = unit_faults.read_units(run)

    assert reading.error and "malformed row" in reading.error, reading.error
    assert [fault.name for fault in reading.failed] == [ARCHIVE], "the unit rows kept"
    assert not reading.jobs, "nothing is claimed about the jobs"


def test_a_well_formed_row_for_another_unit_is_ignored_without_error() -> None:
    """Only malformed rows are errors; unrelated units are filtered quietly."""
    run = manager(
        [unit_row("other.service"), unit_row(ARCHIVE)],
        [job_row("other.service", "start", "waiting")],
    )

    reading = unit_faults.read_units(run)

    assert reading.error is None, "well-formed rows are not an error"
    assert [fault.name for fault in reading.failed] == [ARCHIVE], "ours alone"
    assert not reading.jobs, "another unit's job is not ours"


def test_an_escaped_error_stays_within_the_bound_and_ascii() -> None:
    """Escaping expands non-ASCII text, so the bound is applied after it."""
    noisy = "\u00e9" * 400
    refused = lambda argv: subprocess.CompletedProcess(argv, 1, "", noisy)  # noqa: E731

    reading = unit_faults.read_units(refused)

    assert reading.error is not None, "the refusal is reported"
    assert reading.error.isascii(), "the line is ASCII"
    assert len(reading.error) <= BOUND, len(reading.error)


def test_a_raised_manager_error_stays_within_the_bound() -> None:
    """The same bound holds for an error the runner raises."""

    def explode(argv: cabc.Sequence[str]) -> subprocess.CompletedProcess[str]:
        """Fail as a missing busctl does, with a long non-ASCII message."""
        raise systemd.SystemdError("\u00e9" * 400)

    reading = unit_faults.read_units(explode)

    assert reading.error is not None and reading.error.isascii(), "ASCII error"
    assert len(reading.error) <= BOUND, len(reading.error)


JSON_LEAVES = st.one_of(
    st.none(), st.booleans(), st.integers(), st.floats(allow_nan=False), st.text()
)
JSON_VALUES = st.recursive(
    JSON_LEAVES,
    lambda inner: st.one_of(
        st.lists(inner, max_size=4), st.dictionaries(st.text(), inner, max_size=3)
    ),
    max_leaves=12,
)


def _answering(signature: str, rows: object, stdout: str | None) -> Run:
    """Answer each call with ``stdout``, or a typed envelope of ``rows``."""

    def run(argv: cabc.Sequence[str]) -> subprocess.CompletedProcess[str]:
        """Answer both manager calls the same way."""
        body = stdout
        if body is None:
            body = json.dumps({"type": signature, "data": [rows]})
        return subprocess.CompletedProcess(argv, 0, body, "")

    return run


@hp.given(
    rows=JSON_VALUES,
    stdout=st.one_of(st.none(), st.text()),
    stderr=st.text(),
    is_refused=st.booleans(),
    signature=st.sampled_from([UNIT_SIGNATURE, JOB_SIGNATURE, "s"]),
)
def test_a_reading_never_raises_and_bounds_its_error(
    rows: object, stdout: str | None, stderr: str, is_refused: bool, signature: str
) -> None:
    """Whatever the manager answers, the reading is a value within its bounds."""
    answer = _answering(signature, rows, stdout)

    def run(argv: cabc.Sequence[str]) -> subprocess.CompletedProcess[str]:
        """Answer, or refuse with ``stderr`` as a busy bus does."""
        if is_refused:
            return subprocess.CompletedProcess(argv, 1, "", stderr)
        return answer(argv)

    reading = unit_faults.read_units(run)

    assert reading.error is None or reading.error.isascii(), "an ASCII error"
    assert reading.error is None or len(reading.error) <= BOUND, "a bounded error"
    assert all(f.name.startswith(unit_faults.UNIT_PREFIX) for f in reading.failed)
    assert all(j.unit.startswith(unit_faults.UNIT_PREFIX) for j in reading.jobs)


def test_the_command_shows_a_failed_unit_when_the_job_listing_is_refused(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One command shows the failure and the unreadable job list together."""
    run = refusing("ListJobs", "busy", manager([unit_row(ARCHIVE)], []))

    status_cli.main(
        ["--json"],
        query=lambda: dict(HEALTHY),
        units=lambda: unit_faults.read_units(run),
    )

    document = json.loads(capsys.readouterr().out)["units"]
    assert [item["unit"] for item in document["failed"]] == [ARCHIVE], "failure kept"
    assert document["error"] == "public user bus: busy", "refusal named"

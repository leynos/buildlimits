"""Read failed buildlimits units and their queued jobs from the user manager.

``build-limits-status`` asks the supervisor about itself, but a failed archive
or watchdog unit is invisible to the supervisor, so a failure there would show
up nowhere in the status. The manager already knows: it lists failed units and
pending jobs over D-Bus. This module reads that through ``busctl``, like the
rest of the package, so the runtime stays standard-library only. The command
runner is injectable, so tests supply canned manager answers.

A reading never raises. An unreachable manager is a fact worth showing beside
the supervisor's own state, not a reason for the status command to fail.
"""

import dataclasses as dc
import json
import typing as typ

from buildlimits import systemd
from buildlimits.bus_properties import ROOT, SERVICE, busctl_argv

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.systemd import Runner

# Every buildlimits unit shares this prefix: the supervisor, the cache service
# and the archive, retention and watchdog helpers. The manager filters on it, so
# a host with hundreds of units answers only ours.
UNIT_PREFIX = "buildlimits-"
UNIT_PATTERN = f"{UNIT_PREFIX}*"
_MANAGER = "org.freedesktop.systemd1.Manager"
_UNIT_SIGNATURE = "a(ssssssouso)"
_JOB_SIGNATURE = "a(usssoo)"
_MAX_ROWS = 64


@dc.dataclass(frozen=True, slots=True)
class UnitFault:
    """One unit the manager reports as failed.

    Parameters
    ----------
    name : str
        The unit's name.
    active_state : str
        The manager's active state, ``failed`` for every listed unit.
    sub_state : str
        The unit type's finer state, such as ``failed`` or ``exit-code``.
    """

    name: str
    active_state: str
    sub_state: str


@dc.dataclass(frozen=True, slots=True)
class UnitJob:
    """One job the manager has queued or is running for a buildlimits unit.

    Parameters
    ----------
    unit : str
        The unit the job acts on.
    job_type : str
        The job's verb, such as ``start``, ``stop`` or ``restart``.
    state : str
        ``waiting`` or ``running``.
    """

    unit: str
    job_type: str
    state: str


@dc.dataclass(frozen=True, slots=True)
class UnitReading:
    """What the user manager said about the buildlimits units.

    Parameters
    ----------
    failed : tuple[UnitFault, ...]
        The failed units, which may be empty.
    jobs : tuple[UnitJob, ...]
        The pending jobs, which may be empty.
    error : str | None
        Why the manager could not be read, or ``None`` when it answered.
    """

    failed: tuple[UnitFault, ...] = ()
    jobs: tuple[UnitJob, ...] = ()
    error: str | None = None


type UnitReader = cabc.Callable[[], UnitReading]


class _ManagerAnswerError(Exception):
    """The manager's answer was not the typed list this reader expects."""


def read_units(runner: Runner = systemd.run) -> UnitReading:
    """Read the failed units and pending jobs of the buildlimits family.

    Parameters
    ----------
    runner : Runner
        Runs a command; replaced in tests.

    Returns
    -------
    UnitReading
        The reading, with ``error`` set rather than raising when the manager
        cannot be asked or answers in an unexpected shape.

    Examples
    --------
    >>> import subprocess
    >>> refuse = lambda argv: subprocess.CompletedProcess(argv, 1, "", "no bus")
    >>> read_units(refuse).error
    'public user bus: no bus'
    """
    try:
        failed = _rows(runner, _UNIT_SIGNATURE, "ListUnitsByPatterns", *_FAILED_ARGS)
        jobs = _rows(runner, _JOB_SIGNATURE, "ListJobs")
    except (_ManagerAnswerError, systemd.SystemdError) as error:
        return UnitReading(error=ascii(str(error)[:240])[1:-1])
    return UnitReading(
        failed=tuple(_present(_fault(row) for row in failed))[:_MAX_ROWS],
        jobs=tuple(_present(_job(row) for row in jobs))[:_MAX_ROWS],
    )


# The manager filters on one state and one name pattern, so a host with many
# units answers only ours.
_FAILED_ARGS = ("asas", "1", "failed", "1", UNIT_PATTERN)


def _fault(row: list[object]) -> UnitFault | None:
    """Read one ``ListUnitsByPatterns`` row.

    Returns
    -------
    UnitFault | None
        The unit, or ``None`` for a row that is too short or is not ours.
    """
    match row:
        case [str() as name, _description, _load, active, sub, *_rest] if (
            name.startswith(UNIT_PREFIX)
        ):
            return UnitFault(name, str(active), str(sub))
        case _:
            return None


def _job(row: list[object]) -> UnitJob | None:
    """Read one ``ListJobs`` row.

    Returns
    -------
    UnitJob | None
        The job, or ``None`` for a row that is too short or is not ours.
    """
    match row:
        case [_id, str() as unit, kind, state, *_rest] if unit.startswith(UNIT_PREFIX):
            return UnitJob(unit, str(kind), str(state))
        case _:
            return None


def _present[T](entries: cabc.Iterable[T | None]) -> cabc.Iterator[T]:
    """Drop the rows that did not describe one of our units.

    Returns
    -------
    Iterator[T]
        Each entry that is not ``None``.
    """
    return (entry for entry in entries if entry is not None)


def _rows(
    runner: Runner, signature: str, method: str, *arguments: str
) -> list[list[object]]:
    """Call one manager method and return its typed rows.

    Returns
    -------
    list[list[object]]
        The rows of the manager's answer.

    Raises
    ------
    _ManagerAnswerError
        If the call failed or the answer is not a list of rows.
    """
    result = runner(busctl_argv("call", SERVICE, ROOT, _MANAGER, method, *arguments))
    if result.returncode:
        msg = f"public user bus: {result.stderr.strip()[:240]}"
        raise _ManagerAnswerError(msg)
    try:
        body = json.loads(result.stdout)
    except ValueError as error:
        msg = "public user bus returned invalid JSON"
        raise _ManagerAnswerError(msg) from error
    rows = _typed_rows(body, signature)
    if rows is None:
        msg = f"public user bus answered {method} in an unexpected shape"
        raise _ManagerAnswerError(msg)
    return rows


def _typed_rows(body: object, signature: str) -> list[list[object]] | None:
    """Unwrap busctl's single-result envelope when it has ``signature``.

    Returns
    -------
    list[list[object]] | None
        The well-formed rows, or ``None`` when the envelope is malformed.
    """
    match body:
        case {"type": str() as found, "data": [list() as rows]} if found == signature:
            return [row for row in rows if isinstance(row, list)]
        case _:
            return None


def as_document(reading: UnitReading) -> dict[str, object]:
    """Describe a reading as the ``units`` section of the status document.

    Parameters
    ----------
    reading : UnitReading
        The manager's answer.

    Returns
    -------
    dict[str, object]
        A JSON-compatible section: ``failed``, ``jobs`` and ``error``.

    Examples
    --------
    >>> as_document(UnitReading())
    {'failed': [], 'jobs': [], 'error': None}
    """
    return {
        "failed": [
            {
                "unit": fault.name,
                "state": fault.active_state,
                "sub_state": fault.sub_state,
            }
            for fault in reading.failed
        ],
        "jobs": [
            {"unit": job.unit, "type": job.job_type, "state": job.state}
            for job in reading.jobs
        ],
        "error": reading.error,
    }

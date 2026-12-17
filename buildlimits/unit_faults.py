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
        The reading. Each manager call is read on its own, so a refused job
        listing leaves the failed units in the reading and the other way round.
        ``error`` is set, never raised, when a call cannot be made, answers in
        an unexpected shape, or carries a row that does not fit its signature;
        it is ASCII and at most 240 characters.

    Examples
    --------
    >>> import subprocess
    >>> refuse = lambda argv: subprocess.CompletedProcess(argv, 1, "", "no bus")
    >>> read_units(refuse).error
    'public user bus: no bus'
    """
    failed, failed_error = _list(
        runner, _UNIT_SIGNATURE, _UNIT_SHAPE, "ListUnitsByPatterns", *_FAILED_ARGS
    )
    jobs, jobs_error = _list(runner, _JOB_SIGNATURE, _JOB_SHAPE, "ListJobs")
    # The same refusal on both calls is one fact, so it is named once.
    errors = dict.fromkeys(error for error in (failed_error, jobs_error) if error)
    return UnitReading(
        failed=tuple(_present(_fault(row) for row in failed)),
        jobs=tuple(_present(_job(row) for row in jobs)),
        error=_bounded("; ".join(errors)) if errors else None,
    )


# The manager filters on one state and one name pattern, so a host with many
# units answers only ours.
_FAILED_ARGS = ("asas", "1", "failed", "1", UNIT_PATTERN)

# The field types of one row of each answer, in signature order. A row is
# checked against its whole shape before it is filtered by name, so a short or
# mistyped row is an error rather than a unit that silently is not ours.
_UNIT_SHAPE = (str, str, str, str, str, str, str, int, str, str)
_JOB_SHAPE = (int, str, str, str, str, str)


def _bounded(text: str) -> str:
    """Escape ``text`` to ASCII and limit the escaped line to 240 characters.

    The limit applies after escaping, which can expand each character several
    times over, so the line a status report prints stays bounded.

    Returns
    -------
    str
        The escaped, truncated text.
    """
    return ascii(text)[1:-1][:240]


def _list(
    runner: Runner,
    signature: str,
    shape: tuple[type, ...],
    method: str,
    *arguments: str,
) -> tuple[list[list[object]], str | None]:
    """Call one manager method, reporting a failure instead of raising.

    Returns
    -------
    tuple[list[list[object]], str | None]
        The validated rows and no error, or no rows and why the call failed.
    """
    try:
        return _rows(runner, signature, shape, method, *arguments), None
    except (_ManagerAnswerError, systemd.SystemdError) as error:
        return [], str(error)


def _fault(row: list[object]) -> UnitFault | None:
    """Read one validated ``ListUnitsByPatterns`` row.

    Returns
    -------
    UnitFault | None
        The unit, or ``None`` for a well-formed row that is not ours.
    """
    match row:
        case [str() as name, _description, _load, active, sub, *_rest] if (
            name.startswith(UNIT_PREFIX)
        ):
            return UnitFault(name, str(active), str(sub))
        case _:
            return None


def _job(row: list[object]) -> UnitJob | None:
    """Read one validated ``ListJobs`` row.

    Returns
    -------
    UnitJob | None
        The job, or ``None`` for a well-formed row that is not ours.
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
    runner: Runner,
    signature: str,
    shape: tuple[type, ...],
    method: str,
    *arguments: str,
) -> list[list[object]]:
    """Call one manager method and return its validated rows.

    Returns
    -------
    list[list[object]]
        The rows of the manager's answer, each fitting ``shape``.

    Raises
    ------
    _ManagerAnswerError
        If the call failed, the answer is not a list of rows, or a row does not
        fit ``shape``.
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
    if not all(_fits(row, shape) for row in rows):
        msg = f"public user bus answered {method} with a malformed row"
        raise _ManagerAnswerError(msg)
    return typ.cast("list[list[object]]", rows)


def _fits(row: object, shape: tuple[type, ...]) -> bool:
    """Say whether ``row`` is a list of exactly the field types in ``shape``.

    Returns
    -------
    bool
        ``True`` for a well-formed row. A boolean is not an integer here, since
        D-Bus never answers one in an integer field.
    """
    return (
        isinstance(row, list)
        and len(row) == len(shape)
        and all(
            isinstance(field, kind) and not isinstance(field, bool)
            for field, kind in zip(row, shape, strict=True)
        )
    )


def _typed_rows(body: object, signature: str) -> list[object] | None:
    """Unwrap busctl's single-result envelope when it has ``signature``.

    Returns
    -------
    list[object] | None
        The rows as sent, or ``None`` when the envelope is malformed.
    """
    match body:
        case {"type": str() as found, "data": [list() as rows]} if found == signature:
            return rows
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

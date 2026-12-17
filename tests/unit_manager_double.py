"""A scripted user manager for the unit-fault reader's tests."""

import json
import subprocess  # ruff: ignore[suspicious-subprocess-import] - only CompletedProcess values, never a process.
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

ARCHIVE = "buildlimits-outcome-archive.service"
SUPERVISOR = "buildlimits-supervisor.service"


def unit_row(name: str, active: str = "failed", sub: str = "failed") -> list[object]:
    """Describe one unit as ListUnitsByPatterns answers.

    Returns
    -------
    list[object]
        The ten fields of the ``a(ssssssouso)`` row.
    """
    return [name, name, "loaded", active, sub, "", "/org/unit", 0, "", "/"]


def job_row(unit: str, kind: str, state: str) -> list[object]:
    """Describe one job as ListJobs answers.

    Returns
    -------
    list[object]
        The six fields of the ``a(usssoo)`` row.
    """
    return [7, unit, kind, state, "/org/job", "/org/unit"]


def reply(signature: str, rows: list[list[object]]) -> subprocess.CompletedProcess[str]:
    """Wrap rows in the typed JSON envelope ``busctl --json=short`` prints.

    Returns
    -------
    subprocess.CompletedProcess[str]
        A successful ``busctl`` result carrying the envelope.
    """
    body = json.dumps({"type": signature, "data": [rows]})
    return subprocess.CompletedProcess([], 0, body, "")


def manager(
    failed: list[list[object]], jobs: list[list[object]]
) -> cabc.Callable[[cabc.Sequence[str]], subprocess.CompletedProcess[str]]:
    """Answer the two manager calls the reader makes, recording nothing else.

    Returns
    -------
    Callable[[Sequence[str]], subprocess.CompletedProcess[str]]
        A runner that answers ``ListUnitsByPatterns`` and ``ListJobs``.
    """

    def run(argv: cabc.Sequence[str]) -> subprocess.CompletedProcess[str]:
        """Answer one of the two calls from the scripted rows.

        Returns
        -------
        subprocess.CompletedProcess[str]
            The scripted reply for the method named in ``argv``.

        Raises
        ------
        AssertionError
            If the reader makes any other call.
        """
        if "ListUnitsByPatterns" in argv:
            return reply("a(ssssssouso)", failed)
        if "ListJobs" not in argv:
            msg = f"unexpected manager call: {argv}"
            raise AssertionError(msg)
        return reply("a(usssoo)", jobs)

    return run

"""The operator command, ``build-limits-status``.

The command fetches the status document through
:func:`buildlimits.status_client.query` and prints it, either rendered by
:func:`buildlimits.status_render.render` or as raw JSON. Its exit status says
whether the supervisor answered and is healthy. The optional ``--ready``
contract additionally reports whether admission can make progress.

The supervisor cannot see a failed archive or watchdog unit, so the command
also asks the user manager for failed buildlimits units and pending jobs, and
reports them beside the supervisor's own state. They are information, not
health: they never change the exit status, which remains the supervisor's.
"""

import json
import sys
import typing as typ

from buildlimits import status_client, unit_faults
from buildlimits.document_cli import document_parser
from buildlimits.status_render import render
from buildlimits.status_render_units import unit_lines

if typ.TYPE_CHECKING:
    import collections.abc as cabc


_READY_HELP = (
    "require admission readiness. With --ready, exit 0 means healthy and ready; "
    "exit 1 means a query or health failure; exit 3 means not ready or not "
    "reported. Without --ready, exit 0 means healthy and exit 1 means query or "
    "health failure."
)


def main(
    argv: cabc.Sequence[str] | None = None,
    query: cabc.Callable[[], dict[str, object]] | None = None,
    units: unit_faults.UnitReader | None = None,
) -> int:
    """Print the supervisor's status.

    Parameters
    ----------
    argv : Sequence[str] | None
        Command-line arguments; ``sys.argv[1:]`` when ``None``.
    query : Callable[[], dict[str, object]] | None
        Fetches the status document; the supervisor's socket when ``None``.
    units : Callable[[], UnitReading] | None
        Reads the failed buildlimits units from the user manager. ``None``
        means the real manager when ``query`` is also the real one, and no
        reading when a test injected ``query``, so a test double for the
        supervisor never reaches the machine's own units.

    Returns
    -------
    int
        Without ``--ready``, 0 when healthy and 1 otherwise. With ``--ready``,
        0 when healthy and admission-ready, 1 on query or health failure, and
        3 when readiness is false or not reported.
    """
    parser = document_parser("build-limits-status")
    parser.add_argument(
        "--ready",
        action="store_true",
        help=_READY_HELP,
    )
    options = parser.parse_args(argv)
    read_units = units
    if query is None:
        query = status_client.query
        read_units = unit_faults.read_units if units is None else units
    try:
        state = query()
    except status_client.StatusQueryError as error:
        print(f"build-limits-status: {error}", file=sys.stderr)
        # A dead supervisor is when its failed neighbours matter most.
        if read_units is not None:
            _print_unit_faults(read_units)
        return 1
    if read_units is not None:
        state["units"] = unit_faults.as_document(read_units())
    print(json.dumps(state, indent=2) if options.json else render(state))
    return _ready_exit(state) if options.ready else (0 if state.get("healthy") else 1)


def _print_unit_faults(read_units: unit_faults.UnitReader) -> None:
    """Name failed units on standard error when the supervisor cannot answer."""
    document = {"units": unit_faults.as_document(read_units())}
    for line in unit_lines(document):
        print(f"build-limits-status: {line}", file=sys.stderr)


def _ready_exit(state: dict[str, object]) -> int:
    """Map one status document to the readiness exit contract.

    Parameters
    ----------
    state : dict[str, object]
        The status document returned by the supervisor.

    Returns
    -------
    int
        1 for unhealthy status, 0 when ready, or 3 when not ready or unreported.

    Examples
    --------
    >>> _ready_exit({"healthy": False})
    1
    >>> _ready_exit({"healthy": True, "admission": {"ready": True}})
    0
    >>> _ready_exit({"healthy": True, "admission": {"ready": False}})
    3
    """
    if not state.get("healthy"):
        return 1
    admission = state.get("admission")
    match admission:
        case {"ready": bool() as ready}:
            return 0 if ready else 3
        case _:
            print(
                "build-limits-status: admission readiness is not reported",
                file=sys.stderr,
            )
            return 3

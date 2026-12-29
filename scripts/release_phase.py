"""Wrap release CLI actions with fixed-size run and timing outcomes.

`release_assets_cli` uses this adapter for each registered command. It records
the phase result and elapsed time without copying external command diagnostics
into the workflow log.
"""

import dataclasses as dc
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@dc.dataclass(frozen=True, slots=True)
class PhaseContext:
    """Explicit diagnostics, e.g. a fixed clock makes elapsed output stable."""

    run_id: str
    clock: cabc.Callable[[], float]
    report: cabc.Callable[[str], None]


def phase(
    name: str, action: cabc.Callable[[], object], context: PhaseContext
) -> cabc.Callable[[], None]:
    """Return a wrapper that reports one release phase, including failures.

    The wrapper reports the phase name, outcome, elapsed seconds, and workflow
    run identifier. It re-raises an action's exception after writing the
    failure outcome.

    Returns
    -------
    collections.abc.Callable[[], None]
        A workflow action that emits one bounded result line and preserves
        exceptions from the wrapped action.

    Examples
    --------
    >>> context = PhaseContext("local", lambda: 0.0, print)
    >>> phase("collect", lambda: None, context)()  # doctest: +ELLIPSIS
    release phase=collect outcome=success elapsed_seconds=... run=...
    """

    def execute() -> None:
        """Run the action and always report its terminal outcome."""
        outcome = "failed"
        started = context.clock()
        try:
            action()
            outcome = "success"
        finally:
            elapsed = context.clock() - started
            run = context.run_id
            context.report(
                f"release phase={name} outcome={outcome} "
                f"elapsed_seconds={elapsed:.3f} run={run}",
            )

    return execute

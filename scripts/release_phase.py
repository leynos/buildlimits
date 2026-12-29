"""Wrap release CLI actions with fixed-size run and timing outcomes.

`release_assets_cli` uses this adapter for each registered command. It records
the phase result and elapsed time without copying external command diagnostics
into the workflow log.
"""

import time
import typing as typ

from scripts.release_environment import workflow_run_id

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def phase(name: str, action: cabc.Callable[[], object]) -> cabc.Callable[[], None]:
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
    >>> phase("collect", lambda: None)()  # doctest: +ELLIPSIS
    release phase=collect outcome=success elapsed_seconds=... run=...
    """

    def execute() -> None:
        """Run the action and always report its terminal outcome."""
        outcome = "failed"
        started = time.monotonic()
        try:
            action()
            outcome = "success"
        finally:
            elapsed = time.monotonic() - started
            run = workflow_run_id()
            print(
                f"release phase={name} outcome={outcome} "
                f"elapsed_seconds={elapsed:.3f} run={run}",
                flush=True,
            )

    return execute

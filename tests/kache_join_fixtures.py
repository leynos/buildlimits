"""Translated event fixtures for pure kache join contract tests."""

from pathlib import PurePosixPath

from buildlimits.kache_join import KacheEvent


def _event(
    result: str = "local_hit",
    *,
    at: float = 105.0,
    name: str = "fixture",
    out: str | None = None,
) -> KacheEvent:
    """Build one kache event, with output paths only for a miss.

    Returns
    -------
    KacheEvent
        Raw paths and translated directories for the pure assignment rule.
    """
    paths = () if out is None else (f"{out}/libfixture.rlib", f"{out}/fixture.d")
    return KacheEvent(
        name,
        result,
        at,
        paths,
        "k",
        tuple(str(PurePosixPath(path).parent) for path in paths),
    )

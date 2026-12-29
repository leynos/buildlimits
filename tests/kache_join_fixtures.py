"""Translated event fixtures for pure kache join contract tests."""

import typing as typ

from buildlimits.kache_directory import output_directory
from buildlimits.kache_join import AdmittedRequest, KacheEvent

if typ.TYPE_CHECKING:
    from buildlimits.kache_values import EventKind, OutputDirectory


def _event(
    result: EventKind = "hit",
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
    directories: tuple[OutputDirectory, ...] = tuple(
        output_directory(path, is_file=True) for path in paths
    )
    return KacheEvent(name, result, at, paths, "k", directories)


def _request(
    group: str = "g1", *, start: float = 100.0, end: float = 110.0, out: str = "/o1"
) -> AdmittedRequest:
    """Build one admitted request that has ended.

    Returns
    -------
    AdmittedRequest
        A request with explicit normalized output-directory identity.
    """
    return AdmittedRequest(group, "fixture", output_directory(out), start, end)

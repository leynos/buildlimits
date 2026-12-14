"""Compose a cached request with the shim that reports its compiler calls.

This is the half of per-request labelling (ADR 014 D2) that decides whether a
request can be wrapped at all: it finds the concrete compiler, installs the
shim for it and builds the argv and environment the request runs with. It owns
no marker; it asks a :class:`MarkerSource` for the path a labelled request
will report to. Every refusal is counted with a closed reason, and none can
fail a build.
"""

import dataclasses as dc
import shutil
import typing as typ
from pathlib import Path

from buildlimits.compiler_resolution import COMPILER_VARIABLE
from buildlimits.compiler_shim import MARKER_VARIABLE, ShimError, install_shim

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.request_fallbacks import FallbackCounter

_WRAPPED_COMPILER = "rustc"
"""The one compiler name sccache's Rust support runs through a shim."""


@dc.dataclass(frozen=True, slots=True)
class LabelPlan:
    """How one cached request is composed.

    Attributes
    ----------
    argv : tuple[str, ...]
        The compiler invocation, with the shim in place of the compiler when
        the request is labelled.
    env : dict[str, str]
        The request's environment, carrying the marker path when labelled and
        never the caller's own marker or compiler variables.
    is_labelled : bool
        Whether the request will report through a marker.
    """

    argv: tuple[str, ...]
    env: dict[str, str]
    is_labelled: bool


class MarkerSource(typ.Protocol):
    """What the composer needs to give a labelled request somewhere to report."""

    def clear_and_reserve(self, group_id: str, /) -> Path:
        """Remove any stale marker for one group, reserve its path and return it."""
        ...


def locate(program: str, env: cabc.Mapping[str, str]) -> Path | None:
    """Find the concrete compiler to wrap, preferring the adapter's answer.

    The adapter's answer is honoured only when it names a compiler of the same
    name as the one requested, so a caller cannot redirect the wrap to another
    program.

    Returns
    -------
    Path | None
        An absolute path to an existing file, or ``None``.
    """
    offered = env.get(COMPILER_VARIABLE)
    chosen = (
        offered if offered and Path(offered).name == Path(program).name else program
    )
    found = chosen if "/" in chosen else shutil.which(chosen, path=env.get("PATH"))
    path = None if found is None else Path(found)
    return path if path is not None and path.is_absolute() and path.is_file() else None


class ShimComposer:
    """Wrap a concrete ``rustc`` in its shim, or leave the request as sent."""

    def __init__(
        self, shims: Path, markers: MarkerSource, fallbacks: FallbackCounter
    ) -> None:
        """Bind the shim root, the marker source and the shared fallback counter."""
        self._shims = shims
        self._marker_source = markers
        self._fallbacks = fallbacks

    def compose(
        self, argv: cabc.Sequence[str], env: cabc.Mapping[str, str], group_id: str
    ) -> LabelPlan:
        """Wrap the concrete compiler in its shim, or fall back unlabelled.

        Parameters
        ----------
        argv : Sequence[str]
            The compiler invocation, with any caller cache layer already
            removed.
        env : Mapping[str, str]
            The request's environment.
        group_id : str
            The admission group the request will run as.

        Returns
        -------
        LabelPlan
            The labelled composition, or the request unchanged with the reason
            counted in the shared fallback counter.
        """
        clean = {
            name: value
            for name, value in env.items()
            if name not in {COMPILER_VARIABLE, MARKER_VARIABLE}
        }
        original = tuple(argv)
        if not original or Path(original[0]).name != _WRAPPED_COMPILER:
            return self._fallback(original, clean, "compiler_unsupported")
        compiler = locate(original[0], env)
        if compiler is None:
            return self._fallback(original, clean, "compiler_unresolved")
        try:
            shim = install_shim(self._shims, str(compiler))
        except ShimError:
            return self._fallback(original, clean, "shim_unavailable")
        marker = self._marker_source.clear_and_reserve(group_id)
        sent = {**clean, MARKER_VARIABLE: str(marker)}
        return LabelPlan((str(shim), *original[1:]), sent, is_labelled=True)

    def _fallback(
        self, argv: tuple[str, ...], env: dict[str, str], reason: str
    ) -> LabelPlan:
        """Count one fallback and return the request unchanged.

        Returns
        -------
        LabelPlan
            An unlabelled plan over the original argv.
        """
        self._fallbacks.record(reason)
        return LabelPlan(argv, env, is_labelled=False)

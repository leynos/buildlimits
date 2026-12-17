"""Compose a cached request with the shim that reports its compiler calls.

This is the half of per-request labelling (ADR 014 D2) that decides whether a
request can be wrapped at all. :meth:`ShimComposer.plan` only decides, by
finding the concrete compiler. :meth:`ShimComposer.compose_and_reserve` then
installs the shim, asks a :class:`MarkerSource` for the path a labelled request
will report to, and builds the argv and environment the request runs with; its
:class:`Labelled` result carries both. The composer owns no marker. Every
refusal is counted with a closed reason, and none can fail a build.
"""

import dataclasses as dc
import os
import shutil
import typing as typ
from pathlib import Path

from buildlimits.compiler_resolution import (
    COMPILER_VARIABLE,
    RESOLUTION_FAILURES,
    UNRESOLVED_VARIABLE,
)
from buildlimits.compiler_shim import MARKER_VARIABLE, ShimError, install_shim

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.request_fallbacks import FallbackCounter

_WRAPPED_COMPILER = "rustc"
"""The one compiler name sccache's Rust support runs through a shim."""


@dc.dataclass(frozen=True, slots=True)
class WrapPlan:
    """The decision to wrap a request: the concrete compiler its shim stands for."""

    compiler: Path


@dc.dataclass(frozen=True, slots=True)
class FallbackPlan:
    """The decision to leave a request to the counter window, with the reason."""

    reason: str


type LabelPlan = WrapPlan | FallbackPlan
"""What :meth:`ShimComposer.plan` decides; deciding touches nothing."""


@dc.dataclass(frozen=True, slots=True)
class Labelled:
    """A request composed after its shim was installed and its marker reserved.

    Attributes
    ----------
    argv : tuple[str, ...]
        The compiler invocation, with the shim in place of the compiler.
    env : dict[str, str]
        The request's environment, carrying the marker path and never the
        caller's own marker or compiler variables.
    shim : Path
        The installed shim that stands in for the compiler.
    marker : Path
        The reserved path the shim reports to.
    """

    argv: tuple[str, ...]
    env: dict[str, str]
    shim: Path
    marker: Path

    @property
    def is_labelled(self) -> bool:
        """Whether the request will report through a marker."""
        return True


@dc.dataclass(frozen=True, slots=True)
class Unlabelled:
    """A request left exactly as sent, so no shim or marker exists for it.

    Attributes
    ----------
    argv : tuple[str, ...]
        The compiler invocation, unchanged.
    env : dict[str, str]
        The request's environment, without the caller's own marker or compiler
        variables.
    """

    argv: tuple[str, ...]
    env: dict[str, str]

    @property
    def is_labelled(self) -> bool:
        """Whether the request will report through a marker."""
        return False


type ComposedLaunch = Labelled | Unlabelled
"""What :meth:`ShimComposer.compose_and_reserve` returns."""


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
    found = (
        chosen
        if "/" in chosen
        else shutil.which(chosen, path=env.get("PATH", os.defpath))
    )
    path = None if found is None else Path(found)
    return path if path is not None and path.is_absolute() and path.is_file() else None


def _without_internal_variables(env: cabc.Mapping[str, str]) -> dict[str, str]:
    """Drop the variables only the supervisor may set, whatever the caller sent.

    Returns
    -------
    dict[str, str]
        A copy of ``env`` without the compiler and marker variables.
    """
    return {
        name: value
        for name, value in env.items()
        if name not in {COMPILER_VARIABLE, MARKER_VARIABLE, UNRESOLVED_VARIABLE}
    }


class ShimComposer:
    """Wrap a concrete ``rustc`` in its shim, or leave the request as sent."""

    def __init__(
        self, shims: Path, markers: MarkerSource, fallbacks: FallbackCounter
    ) -> None:
        """Bind the shim root, the marker source and the shared fallback counter."""
        self._shims = shims
        self._marker_source = markers
        self._fallbacks = fallbacks

    @staticmethod
    def plan(argv: cabc.Sequence[str], env: cabc.Mapping[str, str]) -> LabelPlan:
        """Decide whether a request can be wrapped, changing nothing.

        This is a query: it installs no shim, reserves no marker and counts no
        fallback. :meth:`compose_and_reserve` acts on its answer.

        Parameters
        ----------
        argv : Sequence[str]
            The compiler invocation, with any caller cache layer already
            removed.
        env : Mapping[str, str]
            The request's environment.

        Returns
        -------
        LabelPlan
            :class:`WrapPlan` with the concrete compiler, or
            :class:`FallbackPlan` with the closed reason it cannot be wrapped.
        """
        if not argv or Path(argv[0]).name != _WRAPPED_COMPILER:
            return FallbackPlan("compiler_unsupported")
        # The adapter already tried to name the compiler and says why it could
        # not; only a closed reason is believed, anything else is ignored.
        sent_reason = env.get(UNRESOLVED_VARIABLE)
        if sent_reason in RESOLUTION_FAILURES:
            return FallbackPlan(sent_reason)
        compiler = locate(argv[0], env)
        if compiler is None:
            return FallbackPlan("compiler_unresolved")
        return WrapPlan(compiler)

    def compose_and_reserve(
        self, argv: cabc.Sequence[str], env: cabc.Mapping[str, str], group_id: str
    ) -> ComposedLaunch:
        """Install the shim and reserve the marker, or fall back unlabelled.

        Writes to the file system (the shim) and to the marker source, and
        counts any fallback in the shared counter.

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
        ComposedLaunch
            :class:`Labelled` once the shim and marker exist, or
            :class:`Unlabelled` with the reason counted.
        """
        clean = _without_internal_variables(env)
        original = tuple(argv)
        decision = self.plan(original, env)
        if isinstance(decision, FallbackPlan):
            return self._fallback(original, clean, decision.reason)
        try:
            shim = install_shim(self._shims, str(decision.compiler))
        except ShimError as error:
            return self._fallback(original, clean, error.reason)
        marker = self._marker_source.clear_and_reserve(group_id)
        sent = {**clean, MARKER_VARIABLE: str(marker)}
        return Labelled((str(shim), *original[1:]), sent, shim, marker)

    def _fallback(
        self, argv: tuple[str, ...], env: dict[str, str], reason: str
    ) -> Unlabelled:
        """Count one fallback and return the request unchanged.

        Returns
        -------
        Unlabelled
            The original argv, with nothing reserved.
        """
        self._fallbacks.record(reason)
        return Unlabelled(argv, env)

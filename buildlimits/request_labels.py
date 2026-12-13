"""Compose a cached request with its shim and collect its evidence (ADR 014).

The supervisor owns two small pieces of runtime state under the user's runtime
directory: one shim per concrete compiler and one marker per live group. This
module creates the first lazily, allocates the second and reads it back when
the group's scope empties. Every failure here falls back to the counter window
for that request with a closed reason; nothing in this module can fail a build.
"""

import contextlib
import dataclasses as dc
import os
import shutil
import typing as typ
from pathlib import Path

from buildlimits import cgroups
from buildlimits.compiler_resolution import COMPILER_VARIABLE
from buildlimits.compiler_shim import MARKER_VARIABLE, ShimError, install_shim
from buildlimits.outcome_request_label import RequestEvidence
from buildlimits.request_marker import MarkerDirectory

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.effects import Exit
    from buildlimits.outcome_request_label import ExitEvidence
    from buildlimits.pending_request import Pending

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


class LabelSource(typ.Protocol):
    """What :class:`~buildlimits.groups.Groups` needs from request labelling."""

    fallbacks: dict[str, int]
    """Launches left to the counter window, by closed reason."""

    def plan(self, entry: Pending, argv: tuple[str, ...], /) -> LabelPlan:
        """Compose one cached request, recording on ``entry`` whether it is labelled."""
        ...

    def collect(self, group_id: str, exit_: Exit | None, /) -> RequestEvidence | None:
        """Read one group's evidence once, or ``None`` when it has none."""
        ...

    def discard(self, group_id: str, /) -> None:
        """Forget a group that never ran."""


class NoLabels:
    """The label source for every mode that does not label per request."""

    def __init__(self) -> None:
        """Start with no fallbacks, since nothing is ever composed."""
        self.fallbacks: dict[str, int] = {}

    def plan(self, entry: Pending, argv: tuple[str, ...]) -> LabelPlan:  # ruff: ignore[no-self-use] - protocol member.
        """Leave the request exactly as the caller sent it.

        Returns
        -------
        LabelPlan
            The unchanged argv and environment, unlabelled.
        """
        entry.is_request_labelled = False
        return LabelPlan(argv, dict(entry.request.env), is_labelled=False)

    def collect(  # ruff: ignore[no-self-use] - protocol member.  # pylint: disable=useless-return
        self, _group_id: str, _exit: Exit | None
    ) -> RequestEvidence | None:
        """Report that no group has evidence.

        Returns
        -------
        RequestEvidence | None
            Always ``None``.
        """
        return None

    def discard(self, _group_id: str) -> None:
        """Do nothing: no state was kept for the group."""


NO_LABELS = NoLabels()


def scope_unit(group_id: str) -> str:
    """Return the transient scope unit name the supervisor gives a group.

    Returns
    -------
    str
        ``buildlimits-<pid>-<group>.scope``.

    Examples
    --------
    ``scope_unit("g7")`` is ``"buildlimits-<pid>-g7.scope"``.
    """
    return f"{cgroups.SCOPE_PREFIX}{os.getpid()}-{group_id}{cgroups.SCOPE_SUFFIX}"


def _locate(program: str, env: cabc.Mapping[str, str]) -> Path | None:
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


def _exit_evidence(exit_: Exit | None) -> ExitEvidence:
    """Classify an ending without inventing a status.

    Returns
    -------
    ExitEvidence
        ``unknown`` when the supervisor never saw the leader end.
    """
    code, signal = (None, None) if exit_ is None else (exit_.code, exit_.signal)
    if (code, signal) == (None, None):
        return "unknown"
    return "ok" if code == 0 and signal is None else "failed"


class RequestLabels:
    """Per-request evidence for cached groups composed through a shim."""

    def __init__(self, runtime_dir: Path) -> None:
        """Name the shim root and marker directory under ``runtime_dir``.

        Construction touches nothing on disk; call :meth:`start` before the
        first request is composed.
        """
        self._shims = runtime_dir / "shims"
        self._markers = MarkerDirectory(runtime_dir / "markers")
        self._groups: set[str] = set()
        self.fallbacks: dict[str, int] = {}

    def start(self) -> None:
        """Create the marker directory and clear markers an earlier run left.

        Markers left by an earlier supervisor process belong to no live group.
        """
        self._markers.prepare()
        self._markers.sweep()

    def plan(self, entry: Pending, argv: tuple[str, ...]) -> LabelPlan:
        """Compose one cached request and record the decision on its entry.

        Returns
        -------
        LabelPlan
            The labelled composition, or the request unchanged.
        """
        group_id = entry.group_id
        if group_id is None:
            entry.is_request_labelled = False
            return LabelPlan(argv, dict(entry.request.env), is_labelled=False)
        composed = self.compose(argv, entry.request.env, group_id)
        entry.is_request_labelled = composed.is_labelled
        return composed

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
            counted in :attr:`fallbacks`.
        """
        clean = {
            name: value
            for name, value in env.items()
            if name not in {COMPILER_VARIABLE, MARKER_VARIABLE}
        }
        original = tuple(argv)
        if not original or Path(original[0]).name != _WRAPPED_COMPILER:
            return self._fallback(original, clean, "compiler_unsupported")
        compiler = _locate(original[0], env)
        if compiler is None:
            return self._fallback(original, clean, "compiler_unresolved")
        try:
            shim = install_shim(self._shims, str(compiler))
        except ShimError:
            return self._fallback(original, clean, "shim_unavailable")
        marker = self._markers.path_for(f"{os.getpid()}-{group_id}")
        with contextlib.suppress(OSError):
            marker.unlink()
        self._groups.add(group_id)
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
        self.fallbacks[reason] = self.fallbacks.get(reason, 0) + 1
        return LabelPlan(argv, env, is_labelled=False)

    def collect(self, group_id: str, exit_: Exit | None) -> RequestEvidence | None:
        """Read and forget one labelled group's evidence.

        Returns
        -------
        RequestEvidence | None
            The group's exit and marker evidence, or ``None`` when the group
            was not labelled or its evidence was already collected.
        """
        if group_id not in self._groups:
            return None
        self._groups.discard(group_id)
        marker = self._markers.take(f"{os.getpid()}-{group_id}", scope_unit(group_id))
        return RequestEvidence(exit=_exit_evidence(exit_), marker=marker)

    def discard(self, group_id: str) -> None:
        """Forget a group that never ran, removing any marker it was given."""
        if group_id in self._groups:
            self._groups.discard(group_id)
            self._markers.remove(f"{os.getpid()}-{group_id}")

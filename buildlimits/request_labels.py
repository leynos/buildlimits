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
from buildlimits.compiler_shim import (
    MARKER_VARIABLE,
    OOM_REPORT_VARIABLE,
    OOM_VARIABLE,
    ShimError,
    install_shim,
)
from buildlimits.journal import log
from buildlimits.outcome_request_label import RequestEvidence
from buildlimits.request_marker import MarkerDirectory

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.effects import Exit
    from buildlimits.outcome_request_label import ExitEvidence
    from buildlimits.pending_request import Pending

_WRAPPED_COMPILER = "rustc"
"""The one compiler name sccache's Rust support runs through a shim."""

_SHIM_VARIABLES = frozenset({
    COMPILER_VARIABLE,
    MARKER_VARIABLE,
    OOM_VARIABLE,
    OOM_REPORT_VARIABLE,
})
"""Names the supervisor owns; a caller's copy is never forwarded."""

_REFUSED = (
    "the compiler shim could not raise oom_score_adj to {score}; cache-miss "
    "compiles keep the cache server's score (not logged again)"
)
_UNWRAPPED = (
    "cache-miss compile cannot be ranked ({reason}); it keeps the cache "
    "server's score (not logged again)"
)


@dc.dataclass(frozen=True, slots=True)
class Ranking:
    """How a shim ranks a cache-miss compile for the OOM killer (ADR 016).

    Attributes
    ----------
    score : int
        The ``oom_score_adj`` a real compile is raised to.
    report : Path
        A file the shim creates, once, when the kernel refused the write.
    """

    score: int
    report: Path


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
    """Per-request shim composition: ranking and, while recording, evidence.

    The shim ranks a cache-miss compile whether or not outcomes are recorded,
    because the server's child inherits the server's score. Markers, which label
    outcomes, exist only while recording.
    """

    def __init__(
        self,
        runtime_dir: Path,
        *,
        ranking: Ranking | None = None,
        is_recording: bool = True,
    ) -> None:
        """Prepare the shim root, and the marker directory when recording.

        Parameters
        ----------
        runtime_dir : Path
            Where shims, markers and the ranking report live.
        ranking : Ranking | None
            The score to raise a real compile to, or ``None`` to leave it.
        is_recording : bool
            Whether requests carry a marker. A source that only ranks does no
            file system work until its first request.
        """
        self._shims = runtime_dir / "shims"
        self._markers: MarkerDirectory | None = None
        self._ranking = ranking
        self._groups: set[str] = set()
        self._fallbacks_logged: set[str] = set()
        self._is_report_cleared = False
        self._is_failure_reported = False
        self.fallbacks: dict[str, int] = {}
        if is_recording:
            self._markers = MarkerDirectory(runtime_dir / "markers")
            # Markers left by an earlier supervisor process belong to no live
            # group.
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
            name: value for name, value in env.items() if name not in _SHIM_VARIABLES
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
        sent = {**clean, **self._ranking_env()}
        if self._markers is not None:
            marker = self._markers.path_for(f"{os.getpid()}-{group_id}")
            with contextlib.suppress(OSError):
                marker.unlink()
            self._groups.add(group_id)
            sent[MARKER_VARIABLE] = str(marker)
        return LabelPlan(
            (str(shim), *original[1:]), sent, is_labelled=self._markers is not None
        )

    def _ranking_env(self) -> dict[str, str]:
        """Name the score and the report the shim needs, once the report is clear.

        Returns
        -------
        dict[str, str]
            The shim's ranking variables, or nothing when ranking is off.
        """
        if self._ranking is None:
            return {}
        if not self._is_report_cleared:
            # A refusal reported by an earlier supervisor says nothing about
            # this one.
            self._is_report_cleared = True
            with contextlib.suppress(OSError):
                self._ranking.report.unlink()
        return {
            OOM_VARIABLE: str(self._ranking.score),
            OOM_REPORT_VARIABLE: str(self._ranking.report),
        }

    def _report_refusal(self) -> None:
        """Journal, once, that the shim could not raise a compile's score."""
        # A report is only this supervisor's once it has cleared the last one.
        if not self._is_report_cleared or self._is_failure_reported:
            return
        if self._ranking is None:
            return
        if not self._ranking.report.exists():
            return
        self._is_failure_reported = True
        log(_REFUSED.format(score=self._ranking.score))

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
        if self._ranking is not None and reason not in self._fallbacks_logged:
            self._fallbacks_logged.add(reason)
            log(_UNWRAPPED.format(reason=reason))
        return LabelPlan(argv, env, is_labelled=False)

    def collect(self, group_id: str, exit_: Exit | None) -> RequestEvidence | None:
        """Read and forget one labelled group's evidence.

        Returns
        -------
        RequestEvidence | None
            The group's exit and marker evidence, or ``None`` when the group
            was not labelled or its evidence was already collected.
        """
        self._report_refusal()
        if self._markers is None or group_id not in self._groups:
            return None
        self._groups.discard(group_id)
        marker = self._markers.read(f"{os.getpid()}-{group_id}", scope_unit(group_id))
        return RequestEvidence(exit=_exit_evidence(exit_), marker=marker)

    def discard(self, group_id: str) -> None:
        """Forget a group that never ran, removing any marker it was given."""
        if self._markers is not None and group_id in self._groups:
            self._groups.discard(group_id)
            self._markers.read(f"{os.getpid()}-{group_id}", scope_unit(group_id))

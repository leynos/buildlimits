"""Allocate a request's marker and collect its evidence (ADR 014 D3).

This is the half of per-request labelling that owns the markers: it reserves
one per labelled group, reads it back once when the group's scope empties, and
removes it. It knows nothing of shims or compilers. The supervisor starts it
explicitly before the first request, so constructing it never touches disk.
"""

import contextlib
import os
import typing as typ

from buildlimits import cgroups
from buildlimits.outcome_request_label import RequestEvidence
from buildlimits.request_marker import MarkerDirectory

if typ.TYPE_CHECKING:
    from pathlib import Path

    from buildlimits.effects import Exit
    from buildlimits.outcome_request_label import ExitEvidence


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


def _marker_name(group_id: str) -> str:
    """Return the marker file name, unique to this process and group.

    Returns
    -------
    str
        ``<pid>-<group>``, which :class:`MarkerDirectory` accepts as a name.
    """
    return f"{os.getpid()}-{group_id}"


class MarkerCollector:
    """The markers of the labelled groups that are still live."""

    def __init__(self, root: Path) -> None:
        """Name the marker directory without touching the file system."""
        self._markers = MarkerDirectory(root)
        self._groups: set[str] = set()

    def start(self) -> None:
        """Create the marker directory and clear markers an earlier run left.

        Markers left by an earlier supervisor process belong to no live group.
        """
        self._markers.prepare()
        self._markers.sweep()

    def allocate(self, group_id: str) -> Path:
        """Reserve a fresh marker path for a group that will be labelled.

        Returns
        -------
        Path
            The path the group's shim will write to.
        """
        marker = self._markers.path_for(_marker_name(group_id))
        with contextlib.suppress(OSError):
            marker.unlink()
        self._groups.add(group_id)
        return marker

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
        marker = self._markers.take(_marker_name(group_id), scope_unit(group_id))
        return RequestEvidence(exit=_exit_evidence(exit_), marker=marker)

    def discard(self, group_id: str) -> None:
        """Forget a group that never ran, removing any marker it was given."""
        if group_id in self._groups:
            self._groups.discard(group_id)
            self._markers.remove(_marker_name(group_id))

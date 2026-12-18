"""Reserve a request's marker and collect its evidence (ADR 014 D3).

This is the half of per-request labelling that owns the markers: it reserves
one per labelled group, reads it back once when the group's scope empties, and
removes it. It knows nothing of shims or compilers. The supervisor starts it
explicitly before the first request, so constructing it never touches disk.
"""

import contextlib
import typing as typ

from buildlimits import cgroups
from buildlimits.outcome_request_label import RequestEvidence
from buildlimits.request_marker import MarkerDirectory, MarkerUnreadable

if typ.TYPE_CHECKING:
    from pathlib import Path

    from buildlimits.effects import Exit
    from buildlimits.outcome_request_label import ExitEvidence, MarkerEvidence
    from buildlimits.request_marker import MarkerRead


def scope_unit(group_id: str, process_id: int) -> str:
    """Return the transient scope unit name the supervisor gives a group.

    The supervisor's process identifier is a parameter, supplied once where the
    supervisor is composed, so nothing here reads ambient process state.

    Returns
    -------
    str
        ``buildlimits-<pid>-<group>.scope``.

    Examples
    --------
    ``scope_unit("g7", 4242)`` is ``"buildlimits-4242-g7.scope"``.
    """
    return f"{cgroups.SCOPE_PREFIX}{process_id}-{group_id}{cgroups.SCOPE_SUFFIX}"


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


def _evidence_from(marker: MarkerRead) -> MarkerEvidence:
    """Say what a marker that could not be read proves: nothing.

    A shim that never ran leaves no file, and one that cannot be read cannot
    show a hit, so neither is ever evidence of one.

    Returns
    -------
    MarkerEvidence
        ``unreported`` for an unreadable marker, otherwise its own evidence.
    """
    return "unreported" if isinstance(marker, MarkerUnreadable) else marker


def _marker_name(group_id: str, process_id: int) -> str:
    """Return the marker file name, unique to this process and group.

    Returns
    -------
    str
        ``<pid>-<group>``, which :class:`MarkerDirectory` accepts as a name.
    """
    return f"{process_id}-{group_id}"


class MarkerCollector:
    """The markers of the labelled groups that are still live."""

    def __init__(self, root: Path, process_id: int) -> None:
        """Name the marker directory without touching the file system.

        ``process_id`` is the supervisor's own, which makes marker and scope
        names unique to this process.
        """
        self._process_id = process_id
        self._markers = MarkerDirectory(root)
        self._groups: set[str] = set()

    def start(self) -> None:
        """Create the marker directory and clear markers an earlier run left.

        Markers left by an earlier supervisor process belong to no live group.
        """
        self._markers.prepare()
        self._markers.sweep()

    def clear_and_reserve(self, group_id: str) -> Path:
        """Remove any stale marker at the group's path, then reserve that path.

        A marker already there belongs to no live group (the name carries this
        process's identifier and a group identifier is never reused), so
        deleting it is what keeps old evidence from being read as the new
        request's.

        Returns
        -------
        Path
            The path the group's shim will write to.
        """
        marker = self._markers.path_for(_marker_name(group_id, self._process_id))
        with contextlib.suppress(OSError):
            marker.unlink()
        self._groups.add(group_id)
        return marker

    def take(self, group_id: str, exit_: Exit | None) -> RequestEvidence | None:
        """Read one labelled group's evidence and remove its marker.

        This deletes the marker file and forgets the group, so a second call
        for the same group answers ``None``; it is a command, not a query.

        Returns
        -------
        RequestEvidence | None
            The group's exit and marker evidence, or ``None`` when the group
            was not labelled or its evidence was already collected.
        """
        if group_id not in self._groups:
            return None
        self._groups.discard(group_id)
        read = self._markers.take(
            _marker_name(group_id, self._process_id),
            scope_unit(group_id, self._process_id),
        )
        return RequestEvidence(exit=_exit_evidence(exit_), marker=_evidence_from(read))

    def discard(self, group_id: str) -> None:
        """Forget a group that never ran, removing any marker it was given."""
        if group_id in self._groups:
            self._groups.discard(group_id)
            self._markers.remove(_marker_name(group_id, self._process_id))

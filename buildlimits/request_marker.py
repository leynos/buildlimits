"""Read and bound the per-request marker the compiler shim writes (ADR 014 D3).

A marker is a small text file with one line per compiler call the request's
sccache made: ``probe`` for a hashing call and ``compile <cgroup>`` for the
real compile. The supervisor reads it once, when the group's scope empties, and
removes it with :meth:`MarkerDirectory.take`, so the directory holds at most one
file per live group.
"""

import contextlib
import dataclasses as dc
import os
import re
import stat
import typing as typ

if typ.TYPE_CHECKING:
    from pathlib import Path

    from buildlimits.outcome_request_label import MarkerEvidence

MAX_MARKER_BYTES = 64 * 1024
"""The most of a marker the supervisor reads; a runaway writer cannot grow it."""

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_UNKNOWN_CGROUP = frozenset({"", "unknown"})


@dc.dataclass(frozen=True, slots=True)
class MarkerUnreadable:
    """A marker that could not be opened or read, with the error that says why.

    A missing marker is the ordinary case (the shim never ran), so this is a
    result a caller maps to a policy, not an exception it must catch.
    """

    error: OSError


type MarkerRead = MarkerEvidence | MarkerUnreadable
"""What reading a marker gives: its evidence, or the failure to read it."""


def parse_marker(text: str, scope_unit: str) -> MarkerEvidence:
    r"""Say what a marker proves about one request's compiler calls.

    A compile whose control group has the group's own scope as a path
    component ran in the client, not in the server: sccache could not cache the
    request or lost the server mid-build. Anything that cannot be read
    consistently proves nothing, including a marker whose last record was cut
    short.

    Parameters
    ----------
    text : str
        The marker's content.
    scope_unit : str
        The group's own transient scope unit name.

    Returns
    -------
    MarkerEvidence
        ``unreported`` unless the marker is a consistent report.

    Examples
    --------
    >>> parse_marker("probe\nprobe\n", "g.scope")
    'probes_only'
    >>> parse_marker("probe\ncompile 0::/a/server.service\n", "g.scope")
    'server_compile'
    >>> parse_marker("compile 0::/a/g.scope\n", "g.scope")
    'scope_compile'
    >>> parse_marker("", "g.scope")
    'unreported'
    >>> parse_marker("probe\ncomp", "g.scope")
    'unreported'
    """
    # The shim ends every record with a newline, so a final record without one
    # was cut short and may have lost the compile that followed it.
    if text and not text.endswith("\n"):
        return "unreported"
    probes = 0
    in_scope: list[bool] = []
    for line in text.splitlines():
        kind, _, rest = line.partition(" ")
        match kind:
            case "probe":
                probes += 1
            case "compile":
                cgroup = rest.strip()
                if cgroup in _UNKNOWN_CGROUP:
                    return "unreported"
                in_scope.append(scope_unit in cgroup.split("/"))
    if in_scope:
        if all(in_scope):
            return "scope_compile"
        return "unreported" if any(in_scope) else "server_compile"
    return "probes_only" if probes else "unreported"


class MarkerDirectory:
    """A private directory of single-use request markers."""

    def __init__(self, root: Path) -> None:
        """Name the directory without touching the file system."""
        self._root = root

    def prepare(self) -> None:
        """Create the directory, owner-only, if it does not exist."""
        self._root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def path_for(self, name: str) -> Path:
        """Return the marker path for ``name``.

        Returns
        -------
        Path
            The path inside the marker directory.

        Raises
        ------
        ValueError
            If the name could name a path outside the directory.
        """
        if _NAME.fullmatch(name) is None:
            message = f"invalid marker name {name!r}"
            raise ValueError(message)
        return self._root / name

    def read(self, name: str, scope_unit: str) -> MarkerRead:
        """Read and classify one marker, leaving the file in place.

        Whether a marker that cannot be read counts as evidence of anything is
        the caller's policy; this reader only reports that it could not.

        Returns
        -------
        MarkerRead
            The marker's evidence, or :class:`MarkerUnreadable` when it is
            missing, a symbolic link or otherwise unreadable.
        """
        try:
            text = _read_bounded(self.path_for(name))
        except OSError as error:
            return MarkerUnreadable(error)
        # A cut marker may have lost the compile line, so what is left cannot
        # prove a hit.
        return "unreported" if text is None else parse_marker(text, scope_unit)

    def remove(self, name: str) -> None:
        """Delete one marker, if it exists."""
        with contextlib.suppress(OSError):
            self.path_for(name).unlink()

    def take(self, name: str, scope_unit: str) -> MarkerRead:
        """Read, classify and then remove one marker, so it is used once.

        Returns
        -------
        MarkerRead
            The marker's evidence or failure, as :meth:`read` would report it.
        """
        try:
            return self.read(name, scope_unit)
        finally:
            self.remove(name)

    def sweep(self) -> int:
        """Remove every marker an earlier process left behind.

        Returns
        -------
        int
            How many markers were removed.
        """
        removed = 0
        for path in self._root.iterdir():
            with contextlib.suppress(OSError):
                path.unlink()
                removed += 1
        return removed


def _is_writable_by_us(status: os.stat_result) -> bool:
    """Say whether the shim could have recorded in this marker.

    A marker the supervisor's own user cannot write, or that another user owns,
    may have refused the shim's compile record, so what it holds proves nothing.

    Returns
    -------
    bool
        ``True`` for a regular file this user owns and may write.
    """
    return (
        stat.S_ISREG(status.st_mode)
        and status.st_uid == os.geteuid()
        and bool(status.st_mode & stat.S_IWUSR)
    )


def _read_bounded(path: Path) -> str | None:
    """Read at most the marker bound, refusing a symbolic link.

    Returns
    -------
    str | None
        The text, or ``None`` when the file was longer than the bound or is not
        one the shim could have written.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as handle:
        if not _is_writable_by_us(os.fstat(handle.fileno())):
            return None
        data = handle.read(MAX_MARKER_BYTES + 1)
    if len(data) > MAX_MARKER_BYTES:
        return None
    return data.decode("utf-8", errors="replace")

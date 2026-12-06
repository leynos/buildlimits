"""Procfs watchers for Trucker's background helpers.

The real-binary checks observe helpers that outlive or run beside the wrapper.
The collection helper is started just before its wrapper exits; the read-ahead
helper is a short-lived child of a cache hit. Both are identified by the pinned
executable they run and their private environment, so an unrelated build's
helper cannot be mistaken for this fixture's.
"""

import dataclasses as dc
import threading
import time
import typing as typ
from pathlib import Path

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: How often the watchers scan ``/proc``.
_WATCH_INTERVAL_SECONDS = 0.002


def _proc_bytes(entry: Path, name: str) -> bytes | None:
    """Read one procfs file of a process, or ``None`` when it has gone.

    Returns
    -------
    bytes | None
        The file's bytes, or ``None`` when the process exited or the file
        cannot be read.
    """
    try:
        return (entry / name).read_bytes()
    except OSError:
        return None


def _executable_of(entry: Path) -> Path | None:
    """Resolve the executable a procfs entry is running, or ``None``.

    Returns
    -------
    Path | None
        The resolved executable, or ``None`` when the process exited.
    """
    try:
        return Path(f"/proc/{entry.name}/exe").readlink().resolve()
    except OSError:
        return None


@dc.dataclass(frozen=True, slots=True)
class CollectionIdentity:
    """What identifies this fixture's Trucker collection helper.

    Attributes
    ----------
    executable : Path
        The resolved pinned Trucker binary the helper must be running.
    cache_home : Path
        The private XDG cache home the fixture's wrapper exports.
    """

    executable: Path
    cache_home: Path

    def matches(self, entry: Path) -> bool:
        """Report whether one procfs entry is this fixture's helper.

        Returns
        -------
        bool
            ``True`` only for a process running the pinned executable, carrying
            this fixture's cache home, with ``gc`` in its arguments.
        """
        if _executable_of(entry) != self.executable:
            return False
        marker = f"XDG_CACHE_HOME={self.cache_home}".encode()
        environ = _proc_bytes(entry, "environ")
        if environ is None or marker not in environ.split(b"\0"):
            return False
        argv = _proc_bytes(entry, "cmdline")
        # A freshly forked helper still carries its parent's command line
        # until exec, so a missing ``gc`` is not cached as a negative: the
        # same PID must be recognized once exec installs the argument vector.
        return argv is not None and b"gc" in argv.split(b"\0")


@dc.dataclass(frozen=True, slots=True)
class ReadAheadIdentity:
    """What identifies this fixture's Trucker read-ahead helper.

    Attributes
    ----------
    executable : Path
        The resolved pinned Trucker binary the helper must be running.
    """

    executable: Path

    def matches(self, entry: Path) -> bool:
        """Report whether one procfs entry is this fixture's read-ahead helper.

        Returns
        -------
        bool
            ``True`` only for a process running the pinned executable with
            ``TRUCKER_READ`` in its environment.
        """
        if _executable_of(entry) != self.executable:
            return False
        environ = _proc_bytes(entry, "environ")
        return environ is not None and any(
            value.startswith(b"TRUCKER_READ=") for value in environ.split(b"\0")
        )


def _is_gc_helper(
    entry: Path,
    checked: set[str],
    identity: CollectionIdentity,
) -> bool:
    """Report whether one procfs entry is this fixture's collection helper.

    Parameters
    ----------
    entry : Path
        A directory under ``/proc``.
    checked : set[str]
        Process identifiers already confirmed as helpers.
    identity : CollectionIdentity
        The executable and cache home a matching process must carry.

    Returns
    -------
    bool
        ``True`` only for a process ``identity`` matches, which is then
        remembered in ``checked``.
    """
    if not entry.name.isdigit() or entry.name in checked:
        return False
    if not identity.matches(entry):
        return False
    checked.add(entry.name)
    return True


def _watch_procfs(
    stop: threading.Event,
    sightings: dict[int, str],
    cgroup_of: cabc.Callable[[int | str], str],
    accept: cabc.Callable[[Path, set[str]], bool],
) -> threading.Thread:
    """Record processes the predicate accepts until the caller stops.

    Returns
    -------
    threading.Thread
        The started watcher.
    """
    checked: set[str] = set()

    def watch() -> None:
        """Scan procfs until the caller stops the watcher."""
        while not stop.is_set():
            for entry in Path("/proc").iterdir():
                if not entry.name.isdigit() or entry.name in checked:
                    continue
                if not accept(entry, checked):
                    continue
                line = cgroup_of(entry.name)
                if line:
                    sightings[int(entry.name)] = line
                checked.add(entry.name)
            time.sleep(_WATCH_INTERVAL_SECONDS)

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    return thread


def watch_gc_helpers(
    stop: threading.Event,
    sightings: dict[int, str],
    cgroup_of: cabc.Callable[[int | str], str],
    identity: CollectionIdentity,
) -> threading.Thread:
    """Record every ``trucker gc`` process that appears while it runs.

    The helper is started just before its wrapper exits, so it is reparented
    almost immediately and cannot be found through the wrapper's children.
    The scan reads each process's executable identity and private cache home
    first, which keeps an unrelated build's collection out of the record.

    Parameters
    ----------
    stop : threading.Event
        Set when the watcher should stop.
    sightings : dict[int, str]
        Filled with each helper's process identifier and control-group line.
    cgroup_of : Callable[[int | str], str]
        Reads a process's unified control-group line.
    identity : CollectionIdentity
        The executable and cache home a matching process must carry.

    Returns
    -------
    threading.Thread
        The started watcher.
    """
    return _watch_procfs(
        stop,
        sightings,
        cgroup_of,
        lambda entry, checked: _is_gc_helper(entry, checked, identity),
    )


def watch_read_ahead_helpers(
    stop: threading.Event,
    sightings: dict[int, str],
    cgroup_of: cabc.Callable[[int | str], str],
    identity: ReadAheadIdentity,
) -> threading.Thread:
    """Record every Trucker read-ahead helper that appears while it runs.

    The helper is a plain child of the wrapper and exits once it has read the
    restored libraries, so it is found by its ``TRUCKER_READ`` environment
    rather than through the wrapper's children.

    Returns
    -------
    threading.Thread
        The started watcher.
    """
    return _watch_procfs(
        stop,
        sightings,
        cgroup_of,
        lambda entry, _checked: identity.matches(entry),
    )

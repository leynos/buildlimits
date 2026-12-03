"""Compiler and store probes for the real-Trucker acceptance checks.

The placement checks need a compiler slow enough to observe, a record of the
process that ran it, and a store with enough entries for Trucker's automatic
collection to be visible. This module supplies those pieces; the scope that
runs them lives in :mod:`trucker_scope`.

A compiler record is written to a temporary file and renamed into place, so a
reader never sees the first two lines of a record without the control-group
line that follows them.
"""

import dataclasses as dc
import shlex
import threading
import time
import typing as typ
from pathlib import Path

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: How often the helper watcher scans ``/proc``.
_WATCH_INTERVAL_SECONDS = 0.002

#: The default compiler wait, long enough for Trucker's own version probe and
#: a cold start.
_COMPILER_TIMEOUT_SECONDS = 30.0


def cargo_arguments(source: Path, out_dir: Path, metadata: str) -> tuple[str, ...]:
    """Build the Cargo-shaped compiler arguments Trucker can cache.

    The compiler itself is not part of the vector: Trucker takes it as its own
    first argument and passes the rest to that compiler.

    Returns
    -------
    tuple[str, ...]
        The compiler flags and the source file.
    """
    return (
        "--crate-name",
        "fixture",
        "--crate-type=rlib",
        "--edition=2021",
        "--emit=link,dep-info,metadata",
        "-C",
        f"metadata={metadata}",
        "--out-dir",
        str(out_dir),
        str(source),
    )


@dc.dataclass(frozen=True, slots=True)
class Hold:
    """How a slow compiler waits before delegating to the real one.

    Attributes
    ----------
    seconds : float
        The longest wait before running the real compiler.
    release : Path | None
        A file whose appearance releases the compiler early. ``None`` makes
        the script wait the full ``seconds``.
    """

    seconds: float
    release: Path | None = None


def write_slow_compiler(
    path: Path,
    rustc: str,
    probe_dir: Path,
    hold: Hold,
) -> Path:
    """Write a compiler that records its control group and then compiles.

    Parameters
    ----------
    path : Path
        The script to write.
    rustc : str
        The real compiler the script delegates to.
    probe_dir : Path
        The directory the script records ``compiler.<pid>`` files in.
    hold : Hold
        The longest wait and the optional file that releases it early.

    Returns
    -------
    Path
        The executable script.
    """
    if hold.release is None:
        wait = f"sleep {hold.seconds}"
    else:
        # A bounded handshake: the test reads placement while the wrapper is
        # still alive, then writes this file to let the compile finish.
        wait = (
            f"deadline=$((SECONDS + {int(hold.seconds)}))\n"
            f"while [ ! -e {shlex.quote(str(hold.release))} ] && "
            '[ "$SECONDS" -lt "$deadline" ]; do\n'
            "  sleep 0.05\n"
            "done"
        )
    body = f"""#!/bin/bash
if [ "${{1:-}}" = "-vV" ] || [ "${{1:-}}" = "--version" ]; then
  exec {shlex.quote(rustc)} "$@"
fi
record={shlex.quote(str(probe_dir))}/compiler.$$
{{
  echo "pid=$$"
  echo "ppid=$PPID"
  cat /proc/$$/cgroup
}} > "$record.tmp"
mv "$record.tmp" "$record"
{wait}
exec {shlex.quote(rustc)} "$@"
"""
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def write_signalling_compiler(path: Path, rustc: str, probe_dir: Path) -> Path:
    """Write a compiler that records each compile and kills itself.

    The version probe must still reach the real compiler: Trucker checks the
    compiler's release before caching. A compile invocation appends one line
    to ``probe_dir/invocations`` and then signals itself, so the caller can
    count runs and observe how the wrapper reports the signal.

    Returns
    -------
    Path
        The executable script.
    """
    invocations = shlex.quote(str(probe_dir / "invocations"))
    body = f"""#!/bin/bash
if [ "${{1:-}}" = "-vV" ] || [ "${{1:-}}" = "--version" ]; then
  exec {shlex.quote(rustc)} "$@"
fi
printf 'invoked\\n' >> {invocations}
kill -TERM $$
"""
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _records(probe_dir: Path) -> list[Path]:
    """List complete compiler records, excluding a record still being written.

    Returns
    -------
    list[Path]
        The records, in name order.
    """
    return sorted(
        path for path in probe_dir.glob("compiler.*") if not path.name.endswith(".tmp")
    )


def _record_field(line: str) -> tuple[str, str] | None:
    """Return the field one compiler-record line contributes, or ``None``.

    Returns
    -------
    tuple[str, str] | None
        The field name and value, or ``None`` for a line the record parser
        does not use.
    """
    for name in ("pid", "ppid"):
        prefix = f"{name}="
        if line.startswith(prefix):
            return name, line.removeprefix(prefix)
    if line.startswith("0::"):
        return "cgroup", line
    return None


def compiler_record(probe_dir: Path) -> dict[str, str]:
    """Return the first compiler record a scope wrote.

    Returns
    -------
    dict[str, str]
        ``pid``, ``ppid`` and ``cgroup`` from the compiler's own record.

    Raises
    ------
    AssertionError
        If the compiler never wrote a record.
    """
    records = _records(probe_dir)
    if not records:
        message = "the compiler never recorded its control group"
        raise AssertionError(message)
    text = records[0].read_text(encoding="ascii")
    fields = dict(
        field
        for line in text.splitlines()
        if (field := _record_field(line)) is not None
    )
    if fields.keys() < {"pid", "ppid", "cgroup"}:
        message = text
        raise AssertionError(message)
    return fields


def wait_for_compiler(
    probe_dir: Path, timeout: float = _COMPILER_TIMEOUT_SECONDS
) -> dict[str, str]:
    """Wait for the scope's compiler to record itself.

    Returns
    -------
    dict[str, str]
        The compiler's ``pid``, ``ppid`` and ``cgroup`` record.

    Raises
    ------
    AssertionError
        If the compiler never starts.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _records(probe_dir):
            return compiler_record(probe_dir)
        time.sleep(0.02)
    message = "the scope's compiler never started"
    raise AssertionError(message)


def create_store_entries(cache_home: Path, count: int) -> None:
    """Fill a store with empty entries so an automatic collection has work."""
    entries = cache_home / "trucker" / "entries"
    entries.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        (entries / f"entry{index}").mkdir()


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
    checked: set[str] = set()

    def watch() -> None:
        while not stop.is_set():
            for entry in Path("/proc").iterdir():
                if not _is_gc_helper(entry, checked, identity):
                    continue
                line = cgroup_of(entry.name)
                if line:
                    sightings[int(entry.name)] = line
            time.sleep(_WATCH_INTERVAL_SECONDS)

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    return thread

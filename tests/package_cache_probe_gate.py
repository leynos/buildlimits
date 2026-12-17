"""Park each Cargo compiler probe so a test can inspect the lock around it.

Cargo runs its rustc probes (``rustc -vV`` and the ``___`` target-information
query) through ``RUSTC_WRAPPER``. The gate is that wrapper: it records the probe,
waits for the test to release it, and only then runs the real command. While a
probe is parked the test can sample which Cargo locks are held and read what
Cargo has printed, without any timing assumption (issue #115).
"""

import dataclasses as dc
import enum
import fcntl
import json
import os
import typing as typ

from systemd_harness import wait_for

if typ.TYPE_CHECKING:
    from pathlib import Path

PARK_TIMEOUT_SECONDS = 120
"""Longest a probe stays parked if the test never releases it."""

_GATE_SOURCE = r"""#!{python}
import json
import os
import sys
import time
from pathlib import Path

directory = Path({directory!r})
target = os.environ.get("PROBE_GATE_TARGET")
argv = sys.argv[1:]
pid = os.getpid()
parked = directory / f"{{pid}}.json"
scratch = directory / f"{{pid}}.json.tmp"
scratch.write_text(json.dumps(argv))
scratch.rename(parked)
release = directory / f"{{pid}}.go"
deadline = time.monotonic() + {timeout}
while not release.exists():
    if time.monotonic() > deadline:
        sys.stderr.write("probe gate: probe was never released\n")
        sys.exit(98)
    time.sleep(0.01)
command = [target, *argv] if target else argv
os.execvp(command[0], command)
"""


@dc.dataclass(frozen=True, slots=True)
class ParkedProbe:
    """One compiler probe parked at the gate."""

    pid: int
    argv: tuple[str, ...]

    @property
    def is_version_query(self) -> bool:
        """Whether this is the bare ``rustc -vV`` probe."""
        return self.argv[1:] == ("-vV",)

    @property
    def is_target_info_query(self) -> bool:
        """Whether this is Cargo's ``___`` target-information probe."""
        return "___" in self.argv


class LockState(enum.Enum):
    """What trying an exclusive lock on a Cargo lock file showed."""

    ABSENT = "absent"
    """The file does not exist yet, so nothing can hold it."""
    FREE = "free"
    """The lock was taken and dropped: no other process held it."""
    HELD = "held"
    """Another process holds the lock."""


def try_exclusive_flock(path: Path) -> LockState:
    """Take and drop a non-blocking exclusive lock to see who holds a file.

    The probe briefly takes the lock itself, so call it only while the lock's
    would-be holder is parked and cannot be racing for it.

    Parameters
    ----------
    path : Path
        A Cargo lock file.

    Returns
    -------
    LockState
        ``HELD`` when the non-blocking ``flock`` is refused, ``FREE`` when it
        was granted, and ``ABSENT`` when the file does not exist.
    """
    try:
        descriptor = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return LockState.ABSENT
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return LockState.HELD
    finally:
        os.close(descriptor)
    return LockState.FREE


def _is_held(path: Path) -> bool:
    """Say whether another process holds ``path``; an absent file is not held.

    Returns
    -------
    bool
        ``True`` only when ``try_exclusive_flock`` reports ``HELD``.
    """
    return try_exclusive_flock(path) is LockState.HELD


@dc.dataclass(frozen=True, slots=True)
class LockSample:
    """Which of a Cargo home's package-cache locks another process held."""

    package_cache_held: bool
    package_cache_mutate_held: bool


def sample_locks(cargo_home: Path) -> LockSample:
    """Take and drop each package-cache lock in turn to see whether it is held.

    This is not a passive read: a free lock is briefly taken. Call it only
    while the Cargo under test is parked at the gate and cannot want the lock.

    Parameters
    ----------
    cargo_home : Path
        The isolated Cargo home whose lock files are tried.

    Returns
    -------
    LockSample
        The locks that were refused. A file that does not exist is not held,
        and is not created.
    """
    return LockSample(
        package_cache_held=_is_held(cargo_home / ".package-cache"),
        package_cache_mutate_held=_is_held(cargo_home / ".package-cache-mutate"),
    )


class ProbeGate:
    """A ``RUSTC_WRAPPER`` that parks every probe until the test releases it.

    Parameters
    ----------
    directory : Path
        Empty directory that owns the gate script and its parked records.
    python : str
        Interpreter written into the gate script's shebang.

    Examples
    --------
    Park, inspect and release probes as they arrive::

        gate = ProbeGate(tmp_path / "gate", sys.executable)
        environment["RUSTC_WRAPPER"] = str(gate.script)
        probe = gate.take_probe(timeout=30)
        locks = sample_locks(cargo_home)
        gate.release(probe)
    """

    def __init__(self, directory: Path, python: str) -> None:
        """Write the executable gate script into ``directory``."""
        self._directory = directory
        directory.mkdir()
        self.script = directory / "probe-gate"
        self.script.write_text(
            _GATE_SOURCE.format(
                python=python,
                directory=str(directory),
                timeout=PARK_TIMEOUT_SECONDS,
            )
        )
        self.script.chmod(0o755)
        self._seen: set[int] = set()

    def take_probe(self, timeout: float) -> ParkedProbe | None:
        """Take the next parked probe; no later call returns it again.

        The probe stays parked until :meth:`release`.

        Parameters
        ----------
        timeout : float
            How long to wait for a probe to park.

        Returns
        -------
        ParkedProbe | None
            The probe, or ``None`` when none parked before the deadline.
        """
        pid = self._next_pid_within(timeout)
        if pid is None:
            return None
        self._seen.add(pid)
        argv = json.loads((self._directory / f"{pid}.json").read_text())
        return ParkedProbe(pid=pid, argv=tuple(argv))

    def release(self, probe: ParkedProbe) -> None:
        """Let a parked probe run its real command."""
        (self._directory / f"{probe.pid}.go").touch()

    def _next_pid_within(self, timeout: float) -> int | None:
        """Wait for a parked record that has not been taken yet.

        Returns
        -------
        int | None
            The lowest unseen parked process id, or ``None`` on timeout.
        """
        found: list[int] = []

        def has_new_probe() -> bool:
            found[:] = sorted(
                int(path.name.removesuffix(".json"))
                for path in self._directory.glob("*.json")
                if int(path.name.removesuffix(".json")) not in self._seen
            )
            return bool(found)

        return found[0] if wait_for(has_new_probe, timeout=timeout) else None

"""Run the real Trucker binary inside a transient systemd scope.

The real-binary placement checks need a scope the test owns and a record of
every process's control group. This module supplies the scope lifecycle and
process observations without the supervisor: the scope is created by
``systemd-run`` exactly as the supervisor creates one, and the compiler that
runs inside it records itself through :mod:`trucker_probe`.

The environment is rebuilt from nothing with ``env -i`` because Trucker
resolves its store, and Cargo resolves its home, from the environment. One
inherited variable would make the probe describe a deployment the check did not
intend.
"""

import contextlib
import os
import signal
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed argv, no shell.
import time
import typing as typ
from pathlib import Path, PurePosixPath

from buildlimits import cgroups, startup

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: The slice that holds the supervisor's compiler scopes. The restart check
#: creates its scope under a private slice with this stem so the drain helper
#: finds it exactly as it would find a survivor after a supervisor crash.
SCOPE_SLICE_STEM = "buildlimits-trucker-probe"


def private_environment(
    root: Path, *, toolchain_bin: Path | None = None
) -> dict[str, str]:
    """Build the environment a scope command runs with.

    Returns
    -------
    dict[str, str]
        ``HOME``, ``XDG_CACHE_HOME`` and a ``PATH`` that reaches the fixture.
    """
    home = root / "home"
    home.mkdir(exist_ok=True)
    cache = root / "cache"
    cache.mkdir(exist_ok=True)
    parts = [
        str(toolchain_bin) if toolchain_bin is not None else "/usr/bin",
        "/usr/bin",
        "/bin",
    ]
    return {
        "HOME": str(home),
        "XDG_CACHE_HOME": str(cache),
        "PATH": os.pathsep.join(parts),
    }


def start_scope(
    unit: str,
    argv: cabc.Sequence[str],
    env: cabc.Mapping[str, str],
    *,
    slice_unit: str | None = None,
) -> subprocess.Popen[bytes]:
    """Start a command in its own transient user scope.

    Parameters
    ----------
    unit : str
        The scope's unit name, which the caller must make unique.
    argv : Sequence[str]
        The command to run inside the scope.
    env : Mapping[str, str]
        The exact environment, applied with ``env -i``.
    slice_unit : str | None
        The slice to place the scope under, or ``None`` for the manager's
        default.

    Returns
    -------
    subprocess.Popen[bytes]
        The ``systemd-run`` client. Its exit means the command it started
        finished, not that the scope is empty: a background helper can remain.
        Call :func:`wait_for_empty` when that distinction matters.
    """
    command = [
        "/usr/bin/systemd-run",
        "--user",
        "--scope",
        "--collect",
        f"--unit={unit}",
    ]
    if slice_unit is not None:
        command.append(f"--slice={slice_unit}")
    command.extend(("/usr/bin/env", "-i"))
    command.extend(f"{name}={value}" for name, value in env.items())
    command.extend(argv)
    return subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )


def cgroup_of(pid: int | str) -> str:
    """Read a process's unified control-group line.

    Returns
    -------
    str
        The ``0::<path>`` line, or an empty string when the process is gone.
    """
    try:
        text = Path(f"/proc/{pid}/cgroup").read_text(encoding="ascii")
    except OSError:
        return ""
    return next((line for line in text.splitlines() if line.startswith("0::")), "")


def scope_directory(line: str) -> Path:
    """Map a ``0::<path>`` control-group line to its directory.

    Returns
    -------
    Path
        The scope's directory under the unified hierarchy.
    """
    _, _, path = line.partition("::")
    return cgroups.directory(PurePosixPath(path))


def slice_directory(slice_unit: str) -> Path:
    """Map a slice unit name to its directory under this user manager.

    Returns
    -------
    Path
        The slice's directory.

    Raises
    ------
    RuntimeError
        If the test is not running under a systemd user manager.
    """
    own = cgroups.own_path()
    if own is None:
        msg = "the test must run under a systemd user manager"
        raise RuntimeError(msg)
    root = startup.user_manager_root(own)
    return cgroups.directory(startup.slice_path(root, slice_unit))


def terminate_scope(line: str) -> None:
    """Kill every process in a scope, as the supervisor's restart does."""
    cgroups.terminate(scope_directory(line), force=True)


def wait_for_empty(line: str, timeout: float = 30.0) -> None:
    """Wait until a scope has no processes left, including its helpers.

    Raises
    ------
    AssertionError
        If the scope still holds a process when the timeout expires.
    OSError
        If the scope's state cannot be read. An unreadable scope is not an
        empty one, so the caller fails rather than treating it as success.
    """  # ruff: ignore[docstring-extraneous-exception] - propagated from cgroups.is_populated.
    directory = scope_directory(line)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not cgroups.is_populated(directory):
            return
        time.sleep(0.05)
    message = f"the scope did not empty: {directory}"
    raise AssertionError(message)


def state_from_stat(text: str) -> str:
    """Read the process state from one ``/proc/<pid>/stat`` line.

    The kernel writes the process name inside parentheses without escaping
    spaces or ``)``, so splitting the whole line on whitespace can read the
    wrong field. The state always follows the last ``)``.

    Returns
    -------
    str
        The single-character state, or an empty string when the line is
        malformed.
    """
    _prefix, separator, rest = text.rpartition(")")
    return rest.split()[0] if separator and rest.split() else ""


def process_alive(pid: int) -> bool:
    """Report whether a process exists and is not a zombie.

    Returns
    -------
    bool
        ``True`` when the process exists and has not become a zombie.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    except OSError:
        return False
    return state_from_stat(stat) != "Z"


def wait_for_gone(pids: cabc.Iterable[int], timeout: float = 30.0) -> None:
    """Wait until every process identifier has exited.

    Raises
    ------
    AssertionError
        If one is still alive when the timeout expires.
    """
    remaining = list(pids)
    deadline = time.monotonic() + timeout
    while remaining:
        alive = [pid for pid in remaining if process_alive(pid)]
        if not alive:
            return
        if time.monotonic() >= deadline:
            message = f"processes survived the scope: {alive}"
            raise AssertionError(message)
        remaining = alive
        time.sleep(0.05)


def end_scope(
    process: subprocess.Popen[bytes], timeout: float = 30.0
) -> tuple[int, str]:
    """Wait for a scope client and return its status and captured output.

    Returns
    -------
    tuple[int, str]
        The client's exit status and its combined output.

    Raises
    ------
    subprocess.TimeoutExpired
        If the client does not exit within the timeout.
    """
    try:
        output, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.send_signal(signal.SIGKILL)
        process.communicate(timeout=timeout)
        raise
    return process.returncode, output.decode(errors="replace")


def stop_unit(unit: str) -> None:
    """Stop a transient scope by unit name, ignoring a unit already gone."""
    name = unit if unit.endswith(".scope") else f"{unit}.scope"
    subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv.
        ["/usr/bin/systemctl", "--user", "stop", name],
        check=False,
        capture_output=True,
        timeout=30,
    )


def _stop_scope(cgroup: str | None, unit: str | None) -> None:
    """Stop a scope through its cgroup, falling back to its unit name.

    Raises
    ------
    OSError
        If the cgroup cannot be read and no unit name is available.
    """
    if cgroup:
        try:
            terminate_scope(cgroup)
        except OSError:
            if unit is None:
                raise
        else:
            return
    if unit:
        stop_unit(unit)


def abort_scope(
    process: subprocess.Popen[bytes],
    cgroup: str | None,
    unit: str | None = None,
) -> None:
    """End a scope a test no longer needs, without failing teardown.

    The scope is killed through its control group when the compiler recorded
    one. If setup failed before that record existed, the unit name is the only
    identity left, so the unit is stopped instead. The client is then killed
    and its pipes are drained, because a failed assertion must not leak a
    descriptor into the next test.

    Parameters
    ----------
    process : subprocess.Popen[bytes]
        The ``systemd-run`` client the test started.
    cgroup : str | None
        The ``0::<path>`` line of the scope, or ``None`` when no compiler ever
        recorded one.
    unit : str | None
        The unit name ``systemd-run`` was given, used when ``cgroup`` is
        ``None``.
    """
    try:
        _stop_scope(cgroup, unit)
    except OSError, subprocess.TimeoutExpired:
        # Teardown must still reap the client when the unit is already gone or
        # will not stop; the client cleanup below is the part it cannot skip.
        pass
    finally:
        if process.poll() is None:
            with contextlib.suppress(OSError):
                process.kill()
        try:
            process.communicate(timeout=30)
        except OSError, ValueError, subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                process.kill()
            with contextlib.suppress(OSError, ValueError, subprocess.TimeoutExpired):
                process.communicate(timeout=30)
        finally:
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    with contextlib.suppress(OSError):
                        stream.close()

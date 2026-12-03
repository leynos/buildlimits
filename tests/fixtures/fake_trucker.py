"""A stand-in for Trucker with the same in-scope process model.

Real Trucker runs the compiler as a child of the wrapper inside the compiler
group's own scope, and starts background helpers that inherit that scope. This
fake keeps the shape without a real crate store:

- ``fake_trucker.py`` with no arguments prints the supported usage text and
  exits 2, which is the bounded health probe's evidence.
- ``fake_trucker.py gc ...`` succeeds without doing anything, so a scenario
  that models the wrapper's automatic collection never waits on real work.
- ``fake_trucker.py <compiler> <args...>`` runs the compiler as its own child
  and relays its exit status, exactly as the real wrapper does.
- ``FAKE_TRUCKER_HELPER`` names a file where a helper records its process
  identifier and control group, and then ignores ``SIGTERM`` until the
  supervisor's grace expires. The helper is started in its own Unix process
  group but not a new control group, mirroring the real collection helper.

The helper is deliberately stubborn: it exists to prove that a token is held
while it lives and that cancellation ends it, so it must not disappear when
the wrapper exits. ``FAKE_TRUCKER_EXITED`` names a file where the wrapper
records its own exit, so a scenario observes that event through the wrapper
rather than by reading a process it does not own.
"""

import os
import pathlib
import signal
import subprocess
import sys
import time
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

#: The usage text the supported release prints, which health recognizes.
USAGE = (
    "usage: RUSTC_WRAPPER=trucker cargo build\n"
    "       trucker stats [--duplicates] [--since <time>]\n"
    "       trucker gc [--all]\n"
)

#: The private argument that runs the long-lived helper.
HELPER_ARGUMENT = "__buildlimits_helper__"

#: The default time a helper ignores termination before exiting on its own.
HELPER_SECONDS = 60.0

#: How long the wrapper waits for a helper to record that it started.
HELPER_START_SECONDS = 5.0


def usage() -> int:
    """Print the supported usage text and return its exit status.

    Returns
    -------
    int
        Always the status the real client uses for usage, 2.
    """
    sys.stderr.write(USAGE)
    return 2


def helper(marker: str, seconds: float) -> int:
    """Record this helper's identity and wait, ignoring polite termination.

    Parameters
    ----------
    marker : str
        The file to write the process identifier to. A sibling ending in
        ``.cgroup`` receives the helper's control-group path.
    seconds : float
        How long to wait before exiting on its own.

    Returns
    -------
    int
        Always zero once the wait finishes.
    """
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    path = pathlib.Path(marker)
    path.write_text(f"{os.getpid()}\n", encoding="ascii")
    pathlib.Path(f"{marker}.cgroup").write_text(
        pathlib.Path("/proc/self/cgroup").read_text(encoding="ascii"),
        encoding="ascii",
    )
    time.sleep(seconds)
    return 0


def start_helper(env: cabc.Mapping[str, str]) -> None:
    """Start the long-lived helper when the scenario asked for one.

    The helper is placed in its own Unix process group, as the real collection
    helper is, but it inherits the wrapper's control group, which is what the
    admission scope already accounts for.

    Parameters
    ----------
    env : Mapping[str, str]
        The wrapper's environment. ``FAKE_TRUCKER_HELPER`` names the marker
        file, and ``FAKE_TRUCKER_HELPER_SECONDS`` overrides the wait.

    Raises
    ------
    RuntimeError
        If the helper never records that it started.
    """
    marker = env.get("FAKE_TRUCKER_HELPER")
    if not marker:
        return
    seconds = env.get("FAKE_TRUCKER_HELPER_SECONDS", str(HELPER_SECONDS))
    # A hosted runner reaps an orphan that carries RUNNER_TRACKING_ID. The
    # helper must outlive its wrapper for the retention check, so it is not
    # given the variable and is left to the supervisor's scope termination.
    helper_env = {
        key: value for key, value in os.environ.items() if key != "RUNNER_TRACKING_ID"
    }
    # The helper must outlive this wrapper, so nothing waits for it to end.
    child = subprocess.Popen(  # pylint: disable=consider-using-with
        [sys.executable, __file__, HELPER_ARGUMENT, marker, seconds],
        env=helper_env,
        process_group=0,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # Wait until the helper has installed its signal disposition and recorded
    # its identity. Without this the scope's first SIGTERM, sent when the
    # wrapper exits, can reach a helper that is still starting Python; the
    # retention property would then be tested against a process that never
    # existed rather than against the wrapper's departure.
    deadline = time.monotonic() + HELPER_START_SECONDS
    while time.monotonic() < deadline:
        if pathlib.Path(marker).exists():
            return
        if child.poll() is not None:
            break
        time.sleep(0.01)
    message = "the fake Trucker helper did not start"
    raise RuntimeError(message)


def record_environment(env: cabc.Mapping[str, str]) -> None:
    """Record the environment the wrapper saw when a scenario asks for it.

    Parameters
    ----------
    env : Mapping[str, str]
        The wrapper's environment. ``FAKE_TRUCKER_RECORD`` names the file to
        write; its absence turns the record off.
    """
    marker = env.get("FAKE_TRUCKER_RECORD")
    if not marker:
        return
    lines = [f"{name}={value}" for name, value in sorted(env.items())]
    pathlib.Path(marker).write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv: list[str], env: cabc.Mapping[str, str]) -> int:
    """Dispatch one fake-Trucker invocation.

    Parameters
    ----------
    argv : list[str]
        The arguments after the program name.
    env : Mapping[str, str]
        The wrapper's environment.

    Returns
    -------
    int
        The exit status.
    """
    record_environment(env)
    if not argv:
        return usage()
    match argv[0]:
        case "gc" | "stats":
            return 0
        case helper_argument if helper_argument == HELPER_ARGUMENT:
            return helper(argv[1], float(argv[2]))
        case _:
            marker = env.get("FAKE_TRUCKER_WRAPPER")
            if marker:
                pathlib.Path(marker).write_text(f"{os.getpid()}\n", encoding="ascii")
            start_helper(env)
            code = subprocess.run(argv, check=False).returncode
            exited = env.get("FAKE_TRUCKER_EXITED")
            if exited:
                # The wrapper's own record of its exit lets a scenario observe
                # that event without reading a process it does not own.
                pathlib.Path(exited).write_text(f"{os.getpid()}\n", encoding="ascii")
            return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], os.environ))

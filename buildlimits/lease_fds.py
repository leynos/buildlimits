"""Keep build-tree lease descriptors out of everything the adapters start.

rust-cleanup's launcher takes a flock per build tree, makes the descriptors
inheritable so the lease outlives a killed launcher, and publishes their
numbers in ``RUST_CLEANUP_LEASE_FDS`` as comma-separated decimal integers.
Cargo and its children inherit them. An adapter's own children must not: an
``sccache`` client that auto-starts a server would leave a daemon holding the
lock, and the lease would then never be released.

Closing them is safe here because Cargo and the launcher keep their own copies
of each descriptor; the kernel keeps the lease until the last copy goes. The
adapters set ``FD_CLOEXEC`` on this process's copy before they start anything,
which also removes it from the descriptors sent to the supervisor for the
admitted compiler.
"""

import contextlib
import fcntl
import os
import sys
import typing as typ

from buildlimits.heartbeat_writer import ProgressWriter

if typ.TYPE_CHECKING:
    import collections.abc as cabc

LEASE_FDS_VARIABLE = "RUST_CLEANUP_LEASE_FDS"

# The launcher never publishes a standard stream, so naming one is an error
# rather than an instruction to change how the compiler's output is wired.
FIRST_LEASE_DESCRIPTOR = 3
# ``fcntl`` takes a C int, so a larger number cannot name a descriptor.
LAST_DESCRIPTOR = 2**31 - 1


def close_on_exec(env: cabc.Mapping[str, str]) -> list[str]:
    """Mark every descriptor named by the lease variable close-on-exec.

    Parameters
    ----------
    env : Mapping[str, str]
        The environment to read ``RUST_CLEANUP_LEASE_FDS`` from.

    Returns
    -------
    list[str]
        The entries that were not usable descriptor numbers, so the caller can
        report them. A well-formed number that is no longer open is stale, not
        malformed, and is skipped silently.

    Examples
    --------
    >>> close_on_exec({})
    []
    >>> close_on_exec({"RUST_CLEANUP_LEASE_FDS": "junk,1"})
    ['junk', '1']
    """
    configured = env.get(LEASE_FDS_VARIABLE, "")
    if not configured:
        return []
    ignored: list[str] = []
    for entry in configured.split(","):
        descriptor = _descriptor(entry)
        if descriptor is None:
            ignored.append(entry)
            continue
        # A closed descriptor is stale, and the launcher's numbers are not
        # trusted enough to fail a compile over.
        with contextlib.suppress(OSError):
            flags = fcntl.fcntl(descriptor, fcntl.F_GETFD)
            fcntl.fcntl(descriptor, fcntl.F_SETFD, flags | fcntl.FD_CLOEXEC)
    return ignored


def release(env: cabc.MutableMapping[str, str]) -> list[str]:
    """Mark the named descriptors close-on-exec, then forget their numbers.

    Once every descendant has the descriptors closed on exec, the numbers in
    ``RUST_CLEANUP_LEASE_FDS`` are stale there. A descendant that reused one for
    another descriptor, such as a jobserver, would otherwise be told to close
    it too when a nested adapter read the variable. A nested rust-cleanup
    launcher is unaffected: it checks each number against its registry, and had
    no usable descriptor left to inherit.

    Parameters
    ----------
    env : MutableMapping[str, str]
        The environment to read the variable from and remove it from; the
        adapters pass ``os.environ``, which their children inherit.

    Returns
    -------
    list[str]
        The entries that were not usable descriptor numbers, as
        :func:`close_on_exec` reports them.

    Examples
    --------
    >>> env = {"RUST_CLEANUP_LEASE_FDS": "999999", "PATH": "/usr/bin"}  # not open
    >>> release(env)
    []
    >>> env
    {'PATH': '/usr/bin'}
    """
    ignored = close_on_exec(env)
    env.pop(LEASE_FDS_VARIABLE, None)
    return ignored


def _descriptor(entry: str) -> int | None:
    """Parse one entry as a descriptor above the standard streams.

    Returns
    -------
    int | None
        The descriptor number, or ``None`` when the entry cannot name one.

    Examples
    --------
    >>> _descriptor("12")
    12
    >>> _descriptor("0010")
    10
    >>> _descriptor("2") is None  # a standard stream
    True
    >>> _descriptor("9" * 5000) is None  # too long to convert, so refused
    True
    >>> _descriptor("fd3") is None
    True
    """
    if not (entry.isascii() and entry.isdigit()):
        return None
    # ``int`` refuses a string past the interpreter's digit limit, so a very
    # long entry must be ruled out by length, after dropping leading zeroes
    # (``0010`` still names 10), before it is ever converted.
    significant = entry.lstrip("0")
    if len(significant) > len(str(LAST_DESCRIPTOR)):
        return None
    number = int(significant or "0")
    return number if FIRST_LEASE_DESCRIPTOR <= number <= LAST_DESCRIPTOR else None


def release_and_warn() -> None:
    """Stop rust-cleanup's lease descriptors reaching anything started from here.

    Warns on stderr about each unusable entry and carries on; see
    :func:`release` for the rules. This is what the adapters call, on the
    process environment.

    Examples
    --------
    >>> os.environ["RUST_CLEANUP_LEASE_FDS"] = "999999"  # not open: stale, silent
    >>> release_and_warn()
    >>> "RUST_CLEANUP_LEASE_FDS" in os.environ
    False
    """
    ignored = release(os.environ)
    if ignored:
        ProgressWriter(sys.stderr).diagnostic(
            "build-limits: warning: ignoring unusable RUST_CLEANUP_LEASE_FDS "
            f"entries {ignored!r}"
        )

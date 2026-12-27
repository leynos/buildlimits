"""Read the compiler label and pulse interval for the adapter.

The adapter builds one Heartbeat from the invocation arguments and environment.
Keep malformed settings out of the scheduler and honour the standalone wrapper's
interval as a fallback, as specified by ADR 023.
"""

import contextlib
import math
import typing as typ
from pathlib import Path

if typ.TYPE_CHECKING:
    import collections.abc as cabc

DEFAULT_HEARTBEAT_SECONDS = 45.0


def crate_label(argv: cabc.Sequence[str]) -> str:
    """Name the crate being compiled, for heartbeat lines.

    Parameters
    ----------
    argv : Sequence[str]
        The compiler argument vector.

    Returns
    -------
    str
        The ``--crate-name`` value, or the compiler's file name.

    Examples
    --------
    >>> crate_label(["rustc", "--crate-name", "serde", "src/lib.rs"])
    'serde'
    >>> crate_label(["/x/rustc", "-vV"])
    'rustc'
    """
    for index, argument in enumerate(argv[:-1]):
        if argument == "--crate-name":
            return argv[index + 1]
    return Path(argv[0]).name


def positive_seconds(
    env: cabc.Mapping[str, str], names: cabc.Iterable[str], default: float
) -> float:
    """Read the first finite, positive duration among several variables.

    An adapter runs inside someone else's build, so a malformed setting must
    not end it with a traceback: an unparsable, non-finite or non-positive
    value is skipped, exactly as if the variable were unset.

    Parameters
    ----------
    env : Mapping[str, str]
        The environment.
    names : Iterable[str]
        The variables to try, in order of precedence.
    default : float
        The duration used when no variable holds a valid value.

    Returns
    -------
    float
        The first valid value, or ``default``.

    Examples
    --------
    >>> positive_seconds({"A": "inf", "B": "2.5"}, ("A", "B"), 9.0)
    2.5
    >>> positive_seconds({"A": "5m"}, ("A",), 9.0)
    9.0
    """
    for name in names:
        with contextlib.suppress(KeyError, ValueError):
            value = float(env[name])
            if math.isfinite(value) and value > 0:
                return value
    return default


def heartbeat_seconds(env: cabc.Mapping[str, str]) -> float:
    """Read the heartbeat interval.

    Parameters
    ----------
    env : Mapping[str, str]
        The environment.

    Returns
    -------
    float
        ``BUILD_LIMITS_HEARTBEAT_SECS``, then ``RUSTC_HEARTBEAT_SECS``, then
        the default; invalid, non-finite or non-positive values fall back to
        the next candidate. Clamp to 0.1 seconds through one day.
    """
    return min(
        86400.0,
        max(
            0.1,
            positive_seconds(
                env,
                ("BUILD_LIMITS_HEARTBEAT_SECS", "RUSTC_HEARTBEAT_SECS"),
                DEFAULT_HEARTBEAT_SECONDS,
            ),
        ),
    )

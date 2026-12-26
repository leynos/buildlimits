"""Decide toolchain-query eligibility from normalized argv and observed identity."""

import enum
import typing as typ
from pathlib import PurePath

from buildlimits.rustc_query_grammar import is_query

if typ.TYPE_CHECKING:
    import collections.abc as cabc

WORKSPACE_DRIVERS = frozenset({"clippy-driver", "dylint-driver"})
WORKSPACE_ARGV_MINIMUM = 3


class WrapperIdentity(enum.Enum):
    """Evidence about the configured wrapper for a single invocation."""

    NOT_CONFIGURED = enum.auto()
    VERIFIED = enum.auto()
    UNVERIFIED = enum.auto()


def workspace_driver(argv: tuple[str, ...]) -> str | None:
    """Select a candidate for identity comparison without resolving paths.

    Returns
    -------
    str | None
        The original driver token for a supported wrapper shape.

    Examples
    --------
    >>> workspace_driver(("./clippy-driver", "rustc", "-vV"))
    './clippy-driver'
    """
    if len(argv) < WORKSPACE_ARGV_MINIMUM:
        return None
    driver, compiler = argv[:2]
    if (
        PurePath(driver).name not in WORKSPACE_DRIVERS
        or PurePath(compiler).name != "rustc"
    ):
        return None
    return driver


def is_normalized_query(
    argv: tuple[str, ...], env: cabc.Mapping[str, str], identity: WrapperIdentity
) -> bool:
    """Classify normalized arguments without probing the execution environment.

    Returns
    -------
    bool
        Whether a direct or single-driver query may bypass admission.

    Examples
    --------
    >>> is_normalized_query(("rustc", "-vV"), {}, WrapperIdentity.NOT_CONFIGURED)
    True
    """
    if argv and PurePath(argv[0]).name == "rustc":
        return is_query(argv[1:], has_driver=False)
    driver = workspace_driver(argv)
    if driver is None:
        return False
    expected = (
        WrapperIdentity.VERIFIED
        if "RUSTC_WORKSPACE_WRAPPER" in env
        else WrapperIdentity.NOT_CONFIGURED
    )
    if identity is not expected:
        return False
    if PurePath(driver).name == "dylint-driver" and _has_dylint_flags(env):
        return False
    return is_query(argv[2:], has_driver=True)


def _has_dylint_flags(env: cabc.Mapping[str, str]) -> bool:
    """Detect Dylint flags that can add unclassified compiler arguments.

    Returns
    -------
    bool
        Whether non-whitespace flags are present.
    """
    flags = env.get("DYLINT_RUSTFLAGS", "")
    return not isinstance(flags, str) or bool(flags.strip())

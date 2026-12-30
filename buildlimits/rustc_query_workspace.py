"""Decide toolchain-query eligibility from normalized argv and observed identity.

Apply the pure admission policy for Clippy and Dylint workspace drivers.
Classify normalized arguments and typed facts without filesystem access.
Use the WrapperIdentity observed by buildlimits.rustc_query, which calls
is_normalized_query. Delegate argument parsing to is_query from
buildlimits.rustc_query_grammar.
"""

import enum
from pathlib import PurePath

from buildlimits.rustc_query_grammar import is_query

WORKSPACE_DRIVERS = frozenset({"clippy-driver", "dylint-driver"})
WORKSPACE_ARGV_MINIMUM = 3


class WrapperIdentity(enum.Enum):
    """Evidence about the configured wrapper for a single invocation."""

    NOT_CONFIGURED = enum.auto()
    VERIFIED = enum.auto()
    UNVERIFIED = enum.auto()


def workspace_driver(argv: tuple[str, ...]) -> str | None:
    """Select a candidate for identity comparison without resolving paths.

    Parameters
    ----------
    argv : tuple[str, ...]
        Original wrapper arguments. The first token must name a supported
        workspace driver and the second must name ``rustc``.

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
    argv: tuple[str, ...],
    identity: WrapperIdentity,
    *,
    wrapper_configured: bool,
    dylint_flags_present: bool,
) -> bool:
    """Classify normalized arguments using the adapter's observations.

    Workspace-driver queries require matching wrapper identity. Reject Dylint
    queries with injected flags. Direct rustc queries depend only on the
    argument grammar.

    Parameters
    ----------
    argv : tuple[str, ...]
        Arguments already normalized by the adapter. Direct queries begin with
        ``rustc``. A workspace query begins with a supported driver followed
        by ``rustc``.
    identity : WrapperIdentity
        Observed identity of the wrapper for this invocation.
    wrapper_configured : bool
        Whether a workspace wrapper is configured. For workspace-driver
        queries, ``identity`` must be ``VERIFIED`` when configured and
        ``NOT_CONFIGURED`` otherwise. Direct rustc queries ignore both inputs.
    dylint_flags_present : bool
        Whether Dylint flags were injected. A Dylint workspace query is
        rejected when this is true. Other query shapes do not use this flag.

    Returns
    -------
    bool
        Whether a direct or single-driver query may bypass admission.

    Examples
    --------
    >>> is_normalized_query(
    ...     ("rustc", "-vV"), WrapperIdentity.NOT_CONFIGURED,
    ...     wrapper_configured=False, dylint_flags_present=False,
    ... )
    True
    """
    if argv and PurePath(argv[0]).name == "rustc":
        return is_query(argv[1:], has_driver=False)
    driver = workspace_driver(argv)
    if driver is None:
        return False
    expected = (
        WrapperIdentity.VERIFIED
        if wrapper_configured
        else WrapperIdentity.NOT_CONFIGURED
    )
    if identity is not expected:
        return False
    if PurePath(driver).name == "dylint-driver" and dylint_flags_present:
        return False
    return is_query(argv[2:], has_driver=True)

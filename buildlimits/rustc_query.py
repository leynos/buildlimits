"""Fail-closed recognition of non-compiling rustc toolchain queries.

Version queries and the allow-listed no-input ``--print`` queries follow
``rustc`` at commit
`a293cc4af8b26701c42738381c0c6f9d2ba881e0`
(``compiler/rustc_driver_impl/src/lib.rs``). The Cargo target-information
grammar follows commit
`fe2f314aef06e688a9517da1ac0577bb1854d01f`
(``src/cargo/core/compiler/build_context/target_info.rs``). Workspace-wrapper
identity and Dylint flag handling follow Dylint commit
`9adfa398661273ca7dc99df9bf2c26ae6f61b1c5` (``driver/src/lib.rs``).

Unknown arguments, wrappers and identities remain admitted. The filesystem is
consulted only when Cargo's ``RUSTC_WORKSPACE_WRAPPER`` is present, to confirm
that the recognized driver token names that configured executable.

Examples
--------
>>> is_toolchain_query(["/toolchain/bin/rustc", "-vV"], {}, "/")
True
>>> is_toolchain_query(["rustc", "--print=cfg", "--emit=link"], {}, "/")
False
>>> is_toolchain_query(["other-wrapper", "rustc", "-vV"], {}, "/")
False
"""

import os
import typing as typ
from pathlib import Path

from buildlimits.compiler_argv import compiler_argv
from buildlimits.rustc_query_workspace import (
    WrapperIdentity,
    is_normalized_query,
    workspace_driver,
)
from buildlimits.toolchain_env import locate_executable

if typ.TYPE_CHECKING:
    import collections.abc as cabc


def is_toolchain_query(
    argv: cabc.Sequence[str | bytes],
    env: cabc.Mapping[str, str],
    cwd: str,
) -> bool:
    """Return whether ``argv`` is an allow-listed rustc query.

    Parameters
    ----------
    argv : Sequence[str | bytes]
        Adapter argv, including the requested compiler and any wrappers.
    env : Mapping[str, str]
        Effective caller environment. Wrapper identity checks use only this
        mapping and never consult the process environment implicitly.
    cwd : str
        Caller working directory used to resolve a configured wrapper.

    Returns
    -------
    bool
        ``True`` only for a recognized query that cannot compile a crate.

    Examples
    --------
    >>> is_toolchain_query(["sccache", "/toolchain/bin/rustc", "--version"], {}, "/")
    True
    >>> is_toolchain_query(["rustc", "-vV", "lib.rs"], {}, "/")
    False
    """
    normalized = _normalized_argv(argv)
    if not normalized:
        return False

    driver = workspace_driver(normalized)
    identity = _observe_identity(driver, env, cwd)
    flags = env.get("DYLINT_RUSTFLAGS", "")
    return is_normalized_query(
        normalized,
        identity,
        wrapper_configured="RUSTC_WORKSPACE_WRAPPER" in env,
        dylint_flags_present=not isinstance(flags, str) or bool(flags.strip()),
    )


def _observe_identity(
    driver: str | None, env: cabc.Mapping[str, str], cwd: str
) -> WrapperIdentity:
    """Compare one candidate with Cargo's wrapper in this invocation only.

    Returns
    -------
    WrapperIdentity
        An empty or unresolvable setting counts as unverified.

    Examples
    --------
    >>> _observe_identity("clippy-driver", {}, "/").name
    'NOT_CONFIGURED'
    """
    if "RUSTC_WORKSPACE_WRAPPER" not in env:
        return WrapperIdentity.NOT_CONFIGURED
    if driver is None:
        return WrapperIdentity.UNVERIFIED

    configured = env["RUSTC_WORKSPACE_WRAPPER"]
    if not isinstance(configured, str) or not configured:
        return WrapperIdentity.UNVERIFIED
    try:
        actual_path = locate_executable(driver, env, cwd)
        configured_path = locate_executable(configured, env, cwd)
        matches = (
            actual_path is not None
            and configured_path is not None
            and Path(actual_path).samefile(configured_path)
        )
    except OSError, TypeError, ValueError:
        return WrapperIdentity.UNVERIFIED
    return WrapperIdentity.VERIFIED if matches else WrapperIdentity.UNVERIFIED


def _normalized_argv(argv: cabc.Sequence[str | bytes]) -> tuple[str, ...] | None:
    """Normalize OS argv and remove only caller sccache layers.

    Returns
    -------
    tuple[str, ...] | None
        Normalized arguments, or ``None`` when an argument file or bad value
        makes the grammar unsafe to inspect.
    """
    try:
        decoded = tuple(os.fsdecode(argument) for argument in argv)
        if any(argument.startswith("@") for argument in decoded):
            return None
        return compiler_argv(decoded)
    except OSError, TypeError, ValueError:
        return None

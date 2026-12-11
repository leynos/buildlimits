"""The compiler probes a real sccache makes before it decides on a compile."""

import os
import subprocess  # ruff: ignore[suspicious-subprocess-import] - fixed fixture argv, never a shell.
import typing as typ

_PROBES = 2
"""sccache calls the compiler twice to hash a request, hit or miss."""


def probe_compiler(request: dict[str, typ.Any], marker: str) -> None:
    """Run the hashing probes against the request's compiler.

    The compiler is the per-request shim (ADR 014), which records each probe
    in the request's marker. ``--print=sysroot`` is answered by the fake
    compiler and is a print, so the shim classes it as a probe.

    Parameters
    ----------
    request : dict[str, Any]
        The client's decoded request, with its compiler vector and directory.
    marker : str
        The marker path the client's environment named.
    """
    for _ in range(_PROBES):
        # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv, no shell.
        subprocess.run(
            [request["argv"][0], "--print=sysroot"],
            cwd=request["cwd"],
            capture_output=True,
            check=False,
            env={**os.environ, "BUILD_LIMITS_REQUEST_MARKER": marker},
        )

"""Build a stand-in rustup proxy beside a stand-in ``rustup`` binary."""

import typing as typ

from rustc_query_support import temporary_executable

if typ.TYPE_CHECKING:
    from pathlib import Path


def make_rustup_proxy(root: Path, source: str = "#!/bin/sh\nexit 0\n") -> Path:
    """Create ``bin/rustup`` and a ``bin/rustc`` symlink to it, as rustup installs.

    Parameters
    ----------
    root : Path
        The directory that will hold ``bin``.
    source : str
        The script the stand-in ``rustup`` contains.

    Returns
    -------
    Path
        The ``rustc`` proxy.
    """
    rustup = temporary_executable(root / "bin" / "rustup", source)
    proxy = root / "bin" / "rustc"
    proxy.symlink_to(rustup)
    return proxy

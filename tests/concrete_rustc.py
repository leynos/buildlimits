"""A concrete fake ``rustc`` that the shim can wrap and nothing can run."""

import typing as typ

if typ.TYPE_CHECKING:
    from pathlib import Path


def concrete_rustc(root: Path) -> Path:
    """Create an executable fake ``rustc`` under ``root`` and return its path.

    Parameters
    ----------
    root : Path
        A directory the test owns.

    Returns
    -------
    Path
        ``root/toolchain/bin/rustc``, an absolute path to a script that exits 0.
    """
    path = root / "toolchain" / "bin" / "rustc"
    path.parent.mkdir(parents=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path

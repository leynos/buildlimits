"""Shared helpers for tests that load a supervisor settings document.

test_config_priority and test_oom_config exercise the same TOML loader.
"""

import typing as typ

from buildlimits import config

if typ.TYPE_CHECKING:
    from pathlib import Path


def load_config_text(tmp_path: Path, text: str) -> config.SupervisorConfig:
    """Write one settings document under ``tmp_path`` and load it.

    Parameters
    ----------
    tmp_path : Path
        Directory the document is written into.
    text : str
        The TOML document.

    Returns
    -------
    config.SupervisorConfig
        The loaded and validated settings.
    """
    path = tmp_path / "s.toml"
    path.write_text(text)
    return config.load(path)

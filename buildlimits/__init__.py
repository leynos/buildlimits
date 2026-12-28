"""Machine-wide admission for concurrent Cargo compilation.

The package provides the compiler adapters that Cargo runs through
``RUSTC_WRAPPER`` and ``RUSTDOC``, the per-owner admission supervisor that
holds guildmaster tokens for admitted compiler groups, and the operator
status, recovery and metrics commands. ``docs/users-guide.md`` describes
their use and ``docs/developers-guide.md`` the internal interfaces.
Public names are imported lazily through module-level ``__getattr__`` so that
accessing one export does not eagerly load the whole package.

Examples
--------
>>> from buildlimits import Admission
>>> Admission(cached=False).submit(1)
[NotifyQueued(request_id=1, position=0), RequestToken()]
"""

import importlib
import typing as typ

if typ.TYPE_CHECKING:
    from buildlimits.admission import Admission, GroupState
    from buildlimits.config import SupervisorConfig, load
    from buildlimits.effects import Exit
    from buildlimits.protocol import PROTOCOL_VERSION, CompileRequest

_EXPORT_MODULES = {
    "Admission": "admission",
    "GroupState": "admission",
    "SupervisorConfig": "config",
    "load": "config",
    "Exit": "effects",
    "PROTOCOL_VERSION": "protocol",
    "CompileRequest": "protocol",
}


def __getattr__(name: str) -> object:
    """Resolve public exports lazily so portable policies import independently.

    Returns
    -------
    object
        The requested public export.

    Raises
    ------
    AttributeError
        If the package does not export the requested name.

    Examples
    --------
    ``from buildlimits import Admission`` resolves the admission implementation.
    A policy import alone does not load the platform adapters.
    """
    module = _EXPORT_MODULES.get(name)
    if module is None:
        msg = f"module {__name__!r} has no attribute {name!r}"
        raise AttributeError(msg)
    value = getattr(importlib.import_module(f".{module}", __name__), name)
    globals()[name] = value
    return value


__all__ = [
    "PROTOCOL_VERSION",
    "Admission",
    "CompileRequest",
    "Exit",
    "GroupState",
    "SupervisorConfig",
    "load",
]

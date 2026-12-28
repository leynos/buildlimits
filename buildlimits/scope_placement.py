"""The compiler placement port owned by the group registry.

Host adapters translate placement failures before they reach group lifecycle
policy. The port describes placing a held process without selecting a transport.
"""

import typing as typ


class PlacementError(Exception):
    """The host refused or could not establish compiler placement."""


class ScopePlacement(typ.Protocol):
    """Place held compiler processes, e.g. before admission releases a child."""

    def start_scope(self, unit: str, pid: int, slice_unit: str) -> None:
        """Place the process or raise PlacementError with the host diagnostic."""
        ...

"""Closed values shared by the pure kache join and its adapters."""

import typing as typ

type EventKind = typ.Literal["hit", "miss", "unmapped"]
"""The only result classifications the domain join accepts."""

OutputDirectory = typ.NewType("OutputDirectory", str)
"""A normalized output-directory identity supplied by the adapter."""

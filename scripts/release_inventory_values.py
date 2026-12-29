"""Pure value shapes shared by archive readers and release inventory policy.

This module contains decoded evidence only. Archive and manifest I/O remains in
release_qualification and release_archive; policy consumes these values without
opening files or decoding serialization formats.
"""

import dataclasses as dc


@dc.dataclass(frozen=True, slots=True)
class WheelValues:
    """Hold parsed wheel evidence, e.g. a pure tag and matching RECORD rows."""

    headers: dict[str, list[str]]
    expected_record: list[list[str]]
    record: list[list[str]]
    members: list[str]
    metadata: tuple[str, str]
    entry_points: dict[str, str]


@dc.dataclass(frozen=True, slots=True)
class SourceValues:
    """Hold parsed sdist evidence, e.g. members and its package identity."""

    members: list[str]
    metadata: tuple[str, str]


@dc.dataclass(frozen=True, slots=True)
class ReleaseInventoryValues:
    """Group the decoded pair, e.g. filenames with wheel and source values."""

    filenames: tuple[str, ...]
    wheel: WheelValues
    source: SourceValues

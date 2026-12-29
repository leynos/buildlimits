"""Translate compiler arguments into the identity used by kache attribution."""

import dataclasses as dc
import typing as typ
from pathlib import Path

from buildlimits.kache_directory import output_directory

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from buildlimits.kache_values import OutputDirectory


@dc.dataclass(frozen=True, slots=True)
class ParsedRequest:
    """The compiler identity extracted before applying ledger commands."""

    crate_name: str
    out_dir: OutputDirectory | None


def _option(argv: cabc.Sequence[str], name: str) -> str | None:
    """Return the value of ``--name VALUE`` or ``--name=VALUE``, if present.

    Returns
    -------
    str | None
        The last such value, or ``None``.
    """
    found = None
    for index, item in enumerate(argv):
        if item == name and index + 1 < len(argv):
            found = argv[index + 1]
        elif item.startswith(f"{name}="):
            found = item.partition("=")[2]
    return found


def parse_request(argv: cabc.Sequence[str], cwd: str) -> ParsedRequest:
    """Extract the final crate/output options and anchor relative directories.

    Returns
    -------
    ParsedRequest
        The name and translated directory, or empty fields for absent options.

    Examples
    --------
    >>> parse_request(["--crate-name=x", "--out-dir", "obj"], "/work").crate_name
    'x'
    """
    name = _option(argv, "--crate-name") or ""
    out_dir = _option(argv, "--out-dir")
    directory = output_directory(str(Path(cwd) / out_dir)) if out_dir else None
    return ParsedRequest(name, directory)

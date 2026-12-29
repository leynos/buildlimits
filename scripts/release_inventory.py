"""Apply release identity policy to parsed wheel and source archive values.

The qualification functions accept the value shapes in release_inventory_values.
Filesystem, TOML and archive decoding belong to release_qualification and
release_archive.
"""

import typing as typ

from scripts.release_assets import ReleaseAssetError

if typ.TYPE_CHECKING:
    from scripts.release_inventory_values import ReleaseInventoryValues

_UNITS = frozenset({
    "buildlimits.slice",
    "buildlimits-compilers.slice",
    "buildlimits-supervisor.service",
    "buildlimits-sccache.service",
    "buildlimits-outcome-archive.service",
    "buildlimits-outcome-archive.timer",
    "supervisor.toml",
})


def require_distribution_inventory(filenames: tuple[str, ...], version: str) -> None:
    """Require the named wheel and source pair, e.g. exact 1.0.0 filenames.

    Raises
    ------
    ReleaseAssetError
        If names do not identify exactly the supported wheel and sdist.

    Examples
    --------
    `require_distribution_inventory(("buildlimits-1.0.0.tar.gz",
    "buildlimits-1.0.0-py3-none-any.whl"), "1.0.0")` returns None.
    """
    expected = tuple(
        sorted((
            f"buildlimits-{version}-py3-none-any.whl",
            f"buildlimits-{version}.tar.gz",
        ))
    )
    if tuple(sorted(filenames)) != expected:
        msg = "unexpected buildlimits distribution inventory"
        raise ReleaseAssetError(msg)


def require_metadata(metadata: tuple[str, str], version: str) -> None:
    """Require package identity, e.g. (buildlimits, 1.0) matches version 1.0.

    Raises
    ------
    ReleaseAssetError
        If parsed evidence does not satisfy release policy.
    """
    if metadata != ("buildlimits", version):
        msg = "distribution metadata disagrees with buildlimits version"
        raise ReleaseAssetError(msg)


def require_units(entries: list[str], prefix: str = "") -> None:
    """Require provisioning members once, e.g. a missing slice is rejected.

    Raises
    ------
    ReleaseAssetError
        If parsed evidence does not satisfy release policy.
    """
    for name in _UNITS:
        if entries.count(f"{prefix}buildlimits/units/{name}") != 1:
            msg = f"missing or duplicate provisioning asset {name}"
            raise ReleaseAssetError(msg)


def require_wheel_headers(headers: dict[str, list[str]]) -> None:
    """Require a pure Python tag, e.g. Tag: py3-none-any.

    Raises
    ------
    ReleaseAssetError
        If parsed evidence does not satisfy release policy.
    """
    expected = {
        "Wheel-Version": ["1.0"],
        "Root-Is-Purelib": ["true"],
        "Tag": ["py3-none-any"],
    }
    if any(headers.get(key) != value for key, value in expected.items()):
        msg = "WHEEL headers disagree with the pure Python release"
        raise ReleaseAssetError(msg)


def require_record(expected: list[list[str]], actual: list[list[str]]) -> None:
    """Require RECORD rows to match archive bytes, e.g. a changed digest fails.

    Raises
    ------
    ReleaseAssetError
        If parsed evidence does not satisfy release policy.
    """
    if sorted(actual) != sorted(expected):
        msg = "wheel RECORD differs from archive contents"
        raise ReleaseAssetError(msg)


def require_entry_points(installed: dict[str, str], expected: dict[str, str]) -> None:
    """Require installed commands, e.g. build-limits-setup maps as declared.

    Raises
    ------
    ReleaseAssetError
        If parsed evidence does not satisfy release policy.
    """
    if installed != expected or "build-limits-setup" not in installed:
        msg = "wheel console scripts disagree with expected installation"
        raise ReleaseAssetError(msg)


def qualify(
    version: str,
    expected_scripts: dict[str, str],
    distribution: ReleaseInventoryValues,
) -> None:
    """Validate parsed release values, e.g. reject a malformed RECORD row.

    Examples
    --------
    `qualify("1.0.0", scripts, distribution)` returns None only when the exact
    archive pair, metadata, provisioning files and console script all match.

    Invalid policy values raise ReleaseAssetError from the matching rule.
    """
    require_distribution_inventory(distribution.filenames, version)
    require_wheel_headers(distribution.wheel.headers)
    require_record(distribution.wheel.expected_record, distribution.wheel.record)
    require_units(distribution.wheel.members)
    require_metadata(distribution.wheel.metadata, version)
    require_entry_points(distribution.wheel.entry_points, expected_scripts)
    require_units(distribution.source.members, f"buildlimits-{version}/")
    require_metadata(distribution.source.metadata, version)

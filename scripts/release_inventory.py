"""Apply release identity policy to parsed wheel and source archive values.

`qualify` asks release_archive to read local archives. Its qualification entry
point also reads project metadata and asks the file adapter for the build pair.
Filename, metadata, provisioning, wheel and
entry-point rules are pure and can be tested without constructing archives.
"""

import tomllib
from pathlib import Path

from scripts.release_archive import (
    read_source,
    read_wheel,
)
from scripts.release_assets import ReleaseAssetError
from scripts.release_files import collect_distributions

_UNITS = frozenset({
    "buildlimits.slice",
    "buildlimits-compilers.slice",
    "buildlimits-supervisor.service",
    "buildlimits-sccache.service",
    "buildlimits-outcome-archive.service",
    "buildlimits-outcome-archive.timer",
    "supervisor.toml",
})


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


def qualify(directory: Path, manifest: Path) -> None:
    """Validate both archives, e.g. malformed RECORD fails before attestation.

    The directory must contain the pure wheel and source archive named for the
    project version. Success returns None; inconsistent contents raise
    ReleaseAssetError.

    Raises
    ------
    ReleaseAssetError
        If archive evidence does not satisfy the release contract.
    """
    project = tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]
    version = project["version"]
    stem = f"buildlimits-{version}"
    files = collect_distributions(directory)
    expected_names = [f"{stem}-py3-none-any.whl", f"{stem}.tar.gz"]
    if [file.name for file in files] != expected_names:
        msg = "unexpected buildlimits distribution inventory"
        raise ReleaseAssetError(msg)
    wheel, source = files
    wheel_values = read_wheel(wheel, stem)
    require_wheel_headers(wheel_values.headers)
    require_record(wheel_values.expected_record, wheel_values.record)
    require_units(wheel_values.members)
    require_metadata(wheel_values.metadata, version)
    require_entry_points(wheel_values.entry_points, project["scripts"])
    source_values = read_source(source, stem)
    require_units(source_values.members, f"{stem}/")
    require_metadata(source_values.metadata, version)


if __name__ == "__main__":
    qualify(Path("dist"), Path("pyproject.toml"))
